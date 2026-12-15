"""Portable Kubio release builds. Never change the checkout or shared Cargo state."""

import collections
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess as sp
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = "x86_64-unknown-linux-gnu"
PROFILE = {
    "CARGO_PROFILE_RELEASE_LTO": "thin",
    "CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "1",
    "CARGO_PROFILE_RELEASE_INCREMENTAL": "false",
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def hash_json(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def save(path, data):
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def read(path):
    return json.loads(path.read_text())


def output(*args, **kw):
    return sp.check_output(args, text=True, **kw).strip()


def checked_channel(pin, rust, cargo):
    channel = tomllib.loads(pin.read_text())["toolchain"]["channel"]
    require(re.fullmatch(r"\d+\.\d+\.\d+", channel), "pin an exact stable Rust version")
    require(
        f"release: {channel}" in rust.splitlines() and cargo.startswith(f"cargo {channel} "),
        f"expected rustc and cargo {channel} from {pin.name}, check PATH and RUSTUP_TOOLCHAIN",
    )
    return channel


def versions():
    rust = output("rustc", "-vV")
    cargo = output("cargo", "-V")
    channel = checked_channel(ROOT / "rust-toolchain.toml", rust, cargo)
    require(f"host: {TARGET}" in rust, "only the tested native Linux toolchain is supported")
    cfg = output("rustc", "--print", "cfg", "--target", TARGET).splitlines()
    features = sorted(s for s in cfg if s.startswith("target_feature="))
    require(features == [f'target_feature="{k}"' for k in ("fxsr", "sse", "sse2")], "CPU baseline")
    return {
        "rust": rust,
        "cargo": cargo,
        "channel": channel,
        "cc": output("cc", "--version").splitlines()[0],
        "linker": output(
            Path(output("rustc", "--print", "sysroot")) / "lib/rustlib" / TARGET / "bin/rust-lld",
            "-flavor",
            "gnu",
            "--version",
        ),
        "target": TARGET,
        "cpu": features,
        "features": ["default", "http3"],
        "profile": PROFILE,
    }


def private_env(work):
    # These inputs can silently replace profile settings or change the target ISA.
    forbidden = (
        "RUSTFLAGS",
        "CARGO_ENCODED_RUSTFLAGS",
        "RUSTC",
        "RUSTC_WRAPPER",
        "RUSTC_WORKSPACE_WRAPPER",
        "CARGO_PROFILE_",
        "CARGO_BUILD_",
        "CARGO_TARGET_X86_64_",
        "CARGO_INCREMENTAL",
        "LLVM_PROFILE_FILE",
        "CFLAGS",
        "CXXFLAGS",
        "LDFLAGS",
        "TARGET_CFLAGS",
        "TARGET_CXXFLAGS",
        "CC_",
        "CXX_",
        "AR_",
        "RUSTC_BOOTSTRAP",
    )
    bad = [
        k
        for k, v in os.environ.items()
        if v and (k.startswith(forbidden) or k in ("CC", "CXX", "AR"))
    ]
    require(not bad, "conflicting environment keys: " + ", ".join(bad))
    home = work / "cargo"
    for folder in [home, *(d / ".cargo" for d in [ROOT, *ROOT.parents])]:
        for name in ("config", "config.toml"):
            require(not (folder / name).exists(), f"unreviewed Cargo settings at {folder / name}")
    return dict(os.environ, CARGO_HOME=str(home), TMPDIR=str(work))


def files(folder):
    return {
        str(p.relative_to(ROOT)): sha(p)
        for p in [
            folder / "Cargo.toml",
            folder / "Cargo.lock",
            *sorted((folder / "src").rglob("*")),
        ]
        if p.is_file()
    }


def inputs():
    return {
        "product": files(ROOT),
        "toolchain": versions(),
        "build_inputs": {
            p: sha(ROOT / p)
            for p in ("rust-toolchain.toml", "scripts/release.py", "scripts/release_build.py")
        },
    }


def binary(work, arm):
    return work / arm / ("" if arm.startswith("A") else TARGET) / "release/kubio"


def command(work, arm, label):
    env = {"CARGO_TARGET_DIR": str(work / label)}
    if arm == "A":
        return ["cargo", "build", "--offline", "--locked", "--release", "-vv"], env
    env.update(PROFILE)
    if arm == "I":
        env.update(RUSTFLAGS=f"-Cprofile-generate={work}/unused")
    elif arm == "P":
        env.update(
            RUSTFLAGS=f"-Cprofile-use={work}/merged.profdata -Cllvm-args=-pgo-warn-missing-function"
        )
    else:
        require(arm == "L", "unknown arm")
    return [
        "cargo",
        "rustc",
        "--offline",
        "--locked",
        "--release",
        "--target",
        TARGET,
        "-vv",
        "--",
        "-C",
        f"link-arg=-Wl,-Map,{work}/{label}.map",
    ], env


def audit(log, arm, flags):
    # Never publish the environment prefixes emitted by cargo -vv.
    crates, warnings = collections.Counter(), []
    main = None
    semantic = {}
    for line in log.splitlines():
        if (
            "CARGO_" not in line
            and "/rustc " not in line
            and re.search(
                r"(no profile data available|profile.*(?:mismatch|out of date|not match|missing)|"
                r"(?:mismatch|missing).*profile|pgo data|function control flow change)",
                line,
                re.IGNORECASE,
            )
        ):
            warnings.append(line.strip())
        if "/rustc --crate-name " not in line:
            continue
        args = shlex.split(line.split("/rustc ", 1)[1].rstrip("`"))
        name = args[1]
        target = "--target" in args
        if arm != "A":
            require(
                all((f in args) == target for f in flags.get("RUSTFLAGS", "").split()),
                "profile scope " + name,
            )
            if target:
                require(args[args.index("--target") + 1] == TARGET, "wrong target")
        options = [
            args[i + 1] if x == "-C" else x[2:] for i, x in enumerate(args) if x.startswith("-C")
        ]
        require(
            not any(
                x.startswith(
                    ("target-cpu=", "target-feature=", "panic=", "overflow-checks=", "incremental=")
                )
                for x in options
            ),
            "unexpected code generation option",
        )
        # Summarize actual target and host crate exceptions including build scripts.
        code = sorted(
            o
            for o in options
            if o.split("=")[0]
            in ("opt-level", "lto", "codegen-units", "strip", "linker-plugin-lto", "embed-bitcode")
        )
        crates[("target" if target else "implicit") + " " + ",".join(code)] += 1
        if target:
            semantic[name] = code + sorted(args[i + 1] for i, x in enumerate(args) if x == "--cfg")
        if name == "kubio":
            main = args
            require(
                "opt-level=3" in options
                and "strip=symbols" in options
                and 'feature="http3"' in args
                and 'feature="default"' in args,
                "release flags",
            )
            if arm != "A":
                require(
                    target and "lto=thin" in options and "codegen-units=1" in options,
                    "ThinLTO flags",
                )
    require(main is not None, "no new product compiler invocation")
    return {
        "rustc_argv": main,
        "crates": dict(crates),
        "target_options": hash_json(semantic),
        "pgo_warning_count": len(warnings),
        "kubio_warnings": sum("kubio" in x for x in warnings),
        "warning_examples": [x[:360] for x in warnings[:4]],
    }


def summary(work, arm, label):
    executable = binary(work, label)
    cmd, env = command(work, arm, label)
    result = audit((work / (label + ".log")).read_text(), arm, env)
    sec = output("size", "-A", executable).splitlines()
    sections = {
        line.split()[0]: int(line.split()[1])
        for line in sec
        if line.startswith((".text ", ".rodata "))
    }
    perf = (work / (label + ".time")).read_text()
    require("Exit status: 0" in perf and len(sections) == 2, "failed build")
    elapsed = next(x for x in perf.splitlines() if "Elapsed (wall clock)" in x).split()[-1]
    rss = next(x for x in perf.splitlines() if "Maximum resident" in x).split()[-1]
    notes = output("readelf", "-p", ".comment", executable)
    require("Linker: LLD" in notes, "unexpected linker")
    require(" .symtab " not in output("readelf", "-SW", executable), "unexpected symbols")
    result.update(
        arm=arm,
        command=cmd,
        environment=env,
        sha256=sha(executable),
        bytes=executable.stat().st_size,
        sections=sections,
        comment=notes,
        elapsed_s=sum(float(t) * 60**i for i, t in enumerate(reversed(elapsed.split(":")))),
        max_rss_kib=int(rss),
        embedded_cargo_paths=executable.read_bytes().count(str(work / "cargo").encode()),
    )
    if arm != "A":
        result["map_sha256"] = sha(work / (label + ".map"))
    return result


def build(work, arm, label):
    cmd, settings = command(work, arm, label)
    dest = work / label
    require(not dest.exists(), "use a clean target")
    try:
        log = work / (label + ".log")
        env = private_env(work) | settings
        with log.open("w") as f:
            sp.run(
                ["/usr/bin/time", "-v", "-o", work / (label + ".time"), *cmd],
                check=True,
                env=env,
                stdout=f,
                stderr=sp.STDOUT,
            )
        result = summary(work, arm, label)
        if arm == "A":
            # Generate an address map on a second link and require byte equality.
            path = work / (label + ".map")
            sp.run(
                [
                    "cargo",
                    "rustc",
                    "--offline",
                    "--locked",
                    "--release",
                    "--",
                    "-C",
                    f"link-arg=-Wl,-Map,{path}",
                ],
                env=env,
                check=True,
            )
            require(sha(binary(work, label)) == result["sha256"], "map changed baseline")
            result["map_sha256"] = sha(path)
        return result
    except BaseException:
        # Only the target of this failed attempt is disposable.
        if dest.is_dir():
            shutil.rmtree(dest)
        raise
