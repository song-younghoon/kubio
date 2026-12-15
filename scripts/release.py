#!/usr/bin/env python3
"""Explicit Linux release pipeline. Run from a private KUBIO_WORK (scripts/env.sh)."""

import argparse
import os
import re
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

from release_build import (
    ROOT,
    TARGET,
    binary,
    build,
    command,
    files,
    hash_json,
    inputs,
    output,
    private_env,
    read,
    require,
    save,
    sha,
)

sys.path.insert(0, str(ROOT / "bench"))
from experiment import exclusive
from m8 import expire

TRAIN_LIMIT_S = 30
STAGES = ("prepare", "instrument", "train", "merge", "build", "verify")
ARMS = {"baseline": "A", "lto": "L", "instrument": "I", "build": "P"}


def profdata(work):
    sysroot = Path(output("rustc", "--print", "sysroot"))
    default = sysroot / "lib/rustlib" / TARGET / "bin/llvm-profdata"
    tool = Path(os.environ.get("LLVM_PROFDATA", default)).resolve()
    require(
        tool.is_file() and os.access(tool, os.X_OK),
        f"missing {tool}, run rustup component add llvm-tools-preview for the pinned Rust",
    )
    env = dict(os.environ, LD_LIBRARY_PATH=str(sysroot / "lib"))
    version = output(tool, "--version", env=env)
    expected = output("rustc", "-vV").split("LLVM version: ")[1].splitlines()[0]
    require(
        re.search(r"LLVM version " + re.escape(expected) + r"(-|\s|$)", version),
        "profdata LLVM mismatch",
    )
    return tool, env, {"version": version, "sha256": sha(tool), "path": str(tool)}


def training_inputs():
    import m19_train

    sources = [
        ROOT / "bench" / p
        for p in ("m19_train.py", "m18_mux.py", "m17_wire.py", "m8_server.py", "run.py")
    ]
    sources.extend(
        ROOT / p
        for p in (
            "tests/requirements.txt",
            "tests/tls.py",
            "bench/m8_report.py",
            "bench/experiment.py",
        )
    )
    return {
        "plan": m19_train.plan(),
        "origin": files(ROOT / "bench/rust-origin"),
        "files": {str(p.relative_to(ROOT)): sha(p) for p in sources},
    }


def profile_summary(text):
    def number(name):
        m = re.search(r"(?m)^" + name + r":\s*([0-9]+)", text)
        require(m and int(m[1]) > 0, "empty or missing " + name)
        return int(m[1])

    functions = number("Total functions")
    maximum = number("Maximum function count")
    examples = []
    for entry in re.split(r"(?m)^  (?=\S)", text):
        lines = entry.splitlines()
        if not lines or "kubio" not in lines[0] or "proxy" not in lines[0]:
            continue
        counts = [
            int(n)
            for line in lines
            if "Block counts:" in line or "Function count:" in line
            for n in re.findall(r"\d+", line)
        ]
        if any(counts):
            examples.append((max(counts), lines[0].strip()[:240]))
    require(examples, "no exercised Kubio proxy counters")
    return {
        "functions": functions,
        "maximum": maximum,
        "active_proxy_symbols": len(examples),
        "top_proxy": [list(e) for e in sorted(examples, reverse=True)[:8]],
    }


def inspect(path, tool, env):
    require(path.is_file() and path.stat().st_size > 0, "empty profile")
    text = output(tool, "show", "--all-functions", "--counts", path, env=env)
    return profile_summary(text)


def raw_files(folder):
    paths = list(folder.iterdir())
    require(
        len(paths) == 1
        and paths[0].suffix == ".profraw"
        and not paths[0].is_symlink()
        and paths[0].is_file()
        and paths[0].stat().st_size > 0,
        "empty or foreign training output",
    )
    return {paths[0].name: sha(paths[0])}


def merge(folder, raw, destination, tool, env):
    require(raw_files(folder) == raw, "raw file changed")
    temp = destination.with_suffix(".pending")
    try:
        sp.run(
            [tool, "merge", "--failure-mode=any", "-o", temp, *(folder / n for n in raw)],
            check=True,
            env=env,
        )
        counts = inspect(temp, tool, env)
        temp.replace(destination)
        return counts
    finally:
        temp.unlink(missing_ok=True)


def validate_train(record, plan, instrument):
    import m19_train

    m19_train.validate(record)
    require(
        record["exit_code"] == 0
        and record["requests"] == plan["requests"]
        and record["sha256"] == instrument
        and [j["observed"] for j in record["jobs"]] == [j["requests"] for j in plan["jobs"]],
        "failed or incomplete training",
    )


def validate_manifest(record, current, profile, tools):
    require(
        record["inputs"] == current
        and record["instrument"]["inputs"] == current
        and record["instrument"]["arm"] == "I"
        and record["training"] == training_inputs()
        and record["llvm"]["sha256"] == tools["sha256"]
        and record["llvm"]["version"] == tools["version"]
        and record["profile_sha256"] == sha(profile),
        "incompatible profile or training manifest",
    )
    instrument = record["instrument"]
    target = Path(instrument["environment"]["CARGO_TARGET_DIR"])
    cmd, flags = command(target.parent, "I", "I")
    require(
        target.is_absolute()
        and instrument["environment"] == flags
        and instrument["command"] == cmd,
        "incompatible instrumentation flags",
    )
    validate_train(record["run"], record["training"]["plan"], instrument["sha256"])


def checked_profile(work, bundle=None):
    directory = bundle if bundle is not None else work
    manifest = read(directory / "profile.json")
    tool, env, tools = profdata(work)
    path = directory / "merged.profdata"
    validate_manifest(manifest, inputs(), path, tools)
    require(manifest["counts"] == inspect(path, tool, env), "profile counters changed")
    return manifest


def artifact(work, arm):
    record = read(work / (arm + ".json"))
    require(
        record["arm"] == arm
        and record["inputs"] == inputs()
        and record["sha256"] == sha(binary(work, arm)),
        "stale build " + arm,
    )
    if arm == "P":
        require(record["kubio_warnings"] == 0, "missing or stale Kubio PGO counters")
    return record


def train(work, cfg):
    import m19_train

    start = time.monotonic()
    instrument = artifact(work, "I")
    origin = work / "train-origin/release/rust-origin"
    require(
        sha(origin) == cfg["origin"] and training_inputs() == cfg["training"],
        "training inputs changed",
    )
    # One attempt per run. A failed process can still emit a syntactically valid profile.
    with (work / "attempt").open("x") as f:
        print(time.time(), file=f)
    old = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, TRAIN_LIMIT_S)
    run = None
    try:
        run = Path(tempfile.mkdtemp(prefix="train-", dir=work))
        raw = run / "raw"
        raw.mkdir()
        require(not any(raw.iterdir()), "stale profile")
        env = dict(os.environ, LLVM_PROFILE_FILE=str(raw / "%p.profraw"), TOKIO_WORKER_THREADS="2")
        record = m19_train.train(binary(work, "I"), run, origin, env)
        validate_train(record, cfg["training"]["plan"], instrument["sha256"])
        require(not (work / "unused").exists(), "unexpected instrumentation")
        return dict(
            **cfg,
            run=record,
            instrument=instrument,
            raw=raw_files(raw),
            raw_dir=run.name,
            elapsed_s=time.monotonic() - start,
        )
    except BaseException:
        if run is not None:
            shutil.rmtree(run)
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def prepare(work):
    env = private_env(work)
    sp.run(["cargo", "fetch", "--locked", "--target", TARGET], env=env, check=True)
    return inputs()


def one(work, stage, bundle=None, rebuild=None):
    env = private_env(work)
    current = inputs()
    if stage == "prepare":
        if (work / "inputs.json").exists():
            require(read(work / "inputs.json") == current, "refuse to replace build inputs")
        save(work / "inputs.json", prepare(work))
        return
    require(read(work / "inputs.json") == current, "build input drift")
    if stage in ARMS:
        arm = ARMS[stage]
        label = arm if not rebuild else arm + "-rebuild"
        require(not (work / label).exists(), "target exists, resume at the next stage")
        if arm == "I":
            profdata(work)
            sp.run(
                [
                    "cargo",
                    "build",
                    "--locked",
                    "--release",
                    "--manifest-path",
                    "bench/rust-origin/Cargo.toml",
                ],
                env=dict(env, CARGO_TARGET_DIR=str(work / "train-origin")),
                check=True,
            )
            save(
                work / "training.json",
                {
                    "inputs": current,
                    "training": training_inputs(),
                    "origin": sha(work / "train-origin/release/rust-origin"),
                },
            )
        if arm == "P":
            if bundle is not None:
                require(
                    not any((work / name).exists() for name in ("merged.profdata", "profile.json")),
                    "refuse to replace local profile",
                )
                rec = checked_profile(work, bundle)
                shutil.copyfile(bundle / "merged.profdata", work / "merged.profdata")
                save(work / "profile.json", rec)
            profile = checked_profile(work)
        result = build(work, arm, label)
        require(inputs() == current, "inputs changed during compilation")
        result.update(inputs=current)
        if arm == "P":
            require(
                result["target_options"] == profile["instrument"]["target_options"]
                and checked_profile(work) == profile,
                "I/P mismatch",
            )
            result.update(
                profile_sha256=profile["profile_sha256"], manifest=sha(work / "profile.json")
            )
        save(work / (label + ".json"), result)
        if rebuild:
            require(result["sha256"] == artifact(work, arm)["sha256"], "non-identical rebuild")
        return
    if stage == "train":
        cfg = read(work / "training.json")
        require(cfg["inputs"] == current, "training plan drift")
        save(work / "train.json", train(work, cfg))
    elif stage == "merge":
        if (work / "profile.json").exists():
            checked_profile(work)
            return
        t0 = time.monotonic()
        record = read(work / "train.json")
        require(
            record["inputs"] == current
            and record["instrument"]["inputs"] == current
            and record["instrument"]["arm"] == "I"
            and record["training"] == training_inputs()
            and record["instrument"] == artifact(work, "I"),
            "instrument or inputs changed",
        )
        validate_train(record["run"], record["training"]["plan"], record["instrument"]["sha256"])
        tool, profenv, tools = profdata(work)
        require(
            Path(record["raw_dir"]).name == record["raw_dir"]
            and record["raw_dir"].startswith("train-"),
            "invalid training directory",
        )
        dest = work / "merged.profdata"
        counts = merge(work / record["raw_dir"] / "raw", record["raw"], dest, tool, profenv)
        save(
            work / "profile.json",
            dict(
                **record,
                llvm=tools,
                counts=counts,
                profile_sha256=sha(dest),
                merge_s=time.monotonic() - t0,
            ),
        )
    elif stage == "verify":
        result = artifact(work, "P")
        require(
            checked_profile(work)["profile_sha256"] == result["profile_sha256"]
            and sha(work / "profile.json") == result["manifest"],
            "wrong PGO artifact",
        )
        executable = binary(work, "P")
        version = output(executable, "--version")
        output(executable, "check", "-c", "examples/hello.toml")
        save(
            work / "verified.json",
            {"version": version, "sha256": result["sha256"], "manifest": result["manifest"]},
        )
    else:
        raise ValueError(stage)


def resume(work, step):
    if step == "prepare" and (work / "inputs.json").exists():
        require(read(work / "inputs.json") == inputs(), "build input drift")
        return True
    if step in ARMS and (work / (ARMS[step] + ".json")).exists():
        artifact(work, ARMS[step])
        return True
    if step == "train" and (work / "train.json").exists():
        record = read(work / "train.json")
        require(
            record["instrument"] == artifact(work, "I") and record["training"] == training_inputs(),
            "training drift",
        )
        validate_train(record["run"], record["training"]["plan"], record["instrument"]["sha256"])
        return True
    if step == "merge" and (work / "profile.json").exists():
        checked_profile(work)
        return True
    # Never skip verification, even for previously verified builds.
    return False


def preflight(work, stages, bundle):
    """Check a proposed build without compilation, training, or importing a profile."""
    private_env(work)
    current = inputs()
    saved = work / "inputs.json"
    if saved.exists():
        require(read(saved) == current, "build input drift")
    print("Rust", current["toolchain"]["channel"], "inputs", hash_json(current))
    if any(stage in stages for stage in ("instrument", "train", "merge", "build", "verify")):
        _, _, llvm = profdata(work)
        print("llvm-profdata", llvm["path"], llvm["sha256"], llvm["version"])
        print("training inputs", hash_json(training_inputs()))
        if bundle is not None or (work / "profile.json").exists():
            checked_profile(work, bundle)


def main():
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("stage", choices=(*STAGES, "baseline", "lto", "all", "rebuild"))
    ap.add_argument("--arm", choices="ALP")
    ap.add_argument("--profile-dir", type=Path)
    ap.add_argument(
        "--resume", action="store_true", help="Continue all from the first incomplete stage"
    )
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    require(__debug__, "assertions must be enabled for verification")
    os.chdir(ROOT)
    w = Path(os.environ["KUBIO_WORK"]).resolve(strict=True)
    require(
        w.is_dir() and not any(c.isspace() or c == "," for c in str(w)),
        "private work path required",
    )
    require((args.stage == "rebuild") == bool(args.arm), "specify --arm only for rebuild")
    require(not args.profile_dir or args.stage == "build", "profile import is only for build")
    require(not args.resume or args.stage == "all", "--resume only with all")
    stages = STAGES if args.stage == "all" else [args.stage]
    if args.arm:
        stages = [{"A": "baseline", "L": "lto", "P": "build"}[args.arm]]
    with exclusive():
        if args.dry_run:
            preflight(w, stages, args.profile_dir)
        for stage in stages:
            if args.resume and resume(w, stage):
                print(stage, "validated", flush=True)
                continue
            print(stage, flush=True)
            if args.dry_run:
                if stage in ARMS:
                    arm = ARMS[stage]
                    print(command(w, arm, arm + ("-rebuild" if args.arm else "")))
                if stage == "train":
                    print(training_inputs()["plan"], "outer deadline (s)", TRAIN_LIMIT_S)
            else:
                one(w, stage, args.profile_dir, args.arm)


if __name__ == "__main__":
    main()
