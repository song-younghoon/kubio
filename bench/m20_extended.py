"""One explicitly authorised L4 experiment. Never called by the M20 short suite."""

import argparse
import contextlib
import json
import os
import platform
import resource
import select
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from experiment import checkpoint, exclusive, restore, stamp
from products import ADAPTERS, PINS, ROOT, binary, digest
from scope import PRODUCTS

HERE = ROOT / "bench"
COMPARISON = ("formal", "tuned", "rate")
FAILURE_ROUNDS, MEMORY_ROUNDS, REST_S = 150, 48, 35
# Only the total idle upstream budget varies, including both private NGINX pools.
IDLE = {
    "kubio": ("kubio.toml", "max_idle = 32", "max_idle = 64"),
    "caddy": ("Caddyfile", "keepalive_idle_conns_per_host 32", "keepalive_idle_conns_per_host 64"),
    "nginx": ("nginx.conf", "keepalive 16;", "keepalive 32;"),
    "traefik": ("dynamic.toml", "maxIdleConnsPerHost = 32", "maxIdleConnsPerHost = 64"),
}


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", required=True, choices=["extended"])
    parser.add_argument(
        "--task", required=True, choices=(*COMPARISON, "steady", "memory", "failure", "connections")
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rate", type=int)
    parser.add_argument("--resume", action="store_true")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--dry-run", action="store_true")
    action.add_argument("--run-l4", action="store_true", help="only after separate user authorisation")
    args = parser.parse_args(argv)
    if args.task == "rate":
        if not args.rate or not 1 <= args.rate <= 1_000_000:
            parser.error("rate needs --rate 1..1000000")
    elif args.rate is not None:
        parser.error("--rate only selects an independent rate experiment")
    if not __debug__ or args.output.is_symlink() or args.output.suffix != ".json":
        parser.error("require assertions and a regular .json output path")
    args.output = args.output.resolve()
    return args


def schedule(args):
    if args.task in COMPARISON:
        cases = ["rate"] if args.task == "rate" else ["a1", "rate", "h2"]
        count = (1 + 4 * len(cases)) * 5
        return {
            "samples": count,
            "estimate_s": 76 * count + 6,
            "cases": cases,
            "rate": args.rate or 12000,
            "idle": 64 if args.task == "tuned" else 32,
        }
    if args.task == "steady":
        return {"samples": 2, "estimate_s": 2 * (15 + 30 * 60 + 5), "rate": 10000}
    if args.task == "connections":
        count = 2 * 4 * 6 * 5
        return {"samples": count, "estimate_s": count * 90, "rate": 10000}
    if args.task == "failure":
        return {"samples": FAILURE_ROUNDS, "estimate_s": FAILURE_ROUNDS * 15}
    return {
        "samples": MEMORY_ROUNDS,
        "estimate_s": MEMORY_ROUNDS * (15 + 60 + REST_S + 5),
        "held": 10000,
        "rest_s": REST_S,
        "rate": 10000,
    }


def manifest(args):
    work = Path(os.environ["KUBIO_WORK"]).resolve()
    tmp = Path(os.environ["TMPDIR"]).resolve()
    if not work.is_relative_to(tmp) or not args.output.parent.is_relative_to(work):
        raise ValueError("use a private output directory in KUBIO_WORK below TMPDIR")
    pins = json.loads((HERE / "results/m19/m20.json").read_text())["files"]
    bins = {"kubio": ROOT / "dist/m19/general/kubio"}
    sources = [Path(__file__), HERE / "experiment.py", HERE / "products.py", HERE / "scope.py"]
    if args.task == "failure":
        sources += [
            ROOT / p for p in ("tests/core.py", "tests/proxy.py", "tests/reload.py", "examples/local.toml")
        ]
        sources += [p for p in (ROOT / "examples/public").rglob("*") if p.is_file()]
    else:
        sources += [HERE / p for p in ("run.py", "load.go", "../tests/tls.py")]
        if args.task in COMPARISON:
            bins.update({k: binary(k) for k in PRODUCTS[1:]})
            bins.update(load=work / "load", rust=work / "origin-target/release/rust-origin")
            sources += [
                HERE / p
                for p in ("m8.py", "m8_server.py", "m8_report.py", "plan.py", "rust-origin/src/main.rs")
            ]
        else:
            sources.append(HERE / "connections.py")
            if args.task != "memory":
                bins["caddy"] = binary("caddy")
            if args.task == "steady":
                sources += [HERE / "soak.py", HERE / "backend.go"]
            else:
                sources += [HERE / "capacity.py", HERE / "capacity_origin.go"]
                if args.task == "memory":
                    bins.update(load=work / "load", origin=work / "capacity-origin")
    files = {k: {"path": str(v), "sha256": digest(v)} for k, v in bins.items()}
    for k in files.keys() & set(PRODUCTS):
        expected = pins["general"] if k == "kubio" else PINS[k]
        if files[k]["sha256"] != expected["sha256"]:
            raise ValueError(f"{k} executable differs from the pinned release")
    group = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().strip().split(":")[-1].lstrip("/")
    cpus = sorted(os.sched_getaffinity(0))
    return dict(
        schema="m20-l4",
        task=args.task,
        output=str(args.output),
        **schedule(args),
        executables=files,
        sources={str(p): digest(p) for p in sources},
        platform=platform.platform(),
        python=sys.version,
        affinity=cpus,
        boot=digest(Path("/proc/sys/kernel/random/boot_id")),
        siblings=[
            Path(f"/sys/devices/system/cpu/cpu{i}/topology/thread_siblings_list").read_text().strip()
            for i in cpus
        ],
        fd_limit=list(resource.getrlimit(resource.RLIMIT_NOFILE)),
        limits={p.name: p.read_text().strip() for p in (group / "cpu.max", group / "memory.max") if p.exists()},
    )


def check_plan(args, plan):
    path = args.output.with_suffix(".plan.json")
    if args.output.exists() != args.resume:
        raise ValueError("use a fresh output or resume an existing result")
    if args.resume and json.loads(args.output.read_text()).get("complete"):
        raise ValueError("already complete")
    if args.dry_run and not args.resume and not path.exists():
        with path.open("x") as stream:
            json.dump(plan, stream, indent=2)
            stream.write("\n")
    if not path.is_file() or json.loads(path.read_text()) != plan:
        raise ValueError("missing dry run or changed plan, binaries, environment or tools")
    print(json.dumps(plan, indent=2), flush=True)


@contextlib.contextmanager
def tuned_adapters():
    """Generate the same tuned templates for preflight and live trials in this process."""
    previous = ADAPTERS.copy()

    def tuned(name):
        def write(folder, *params):
            cmd = previous[name](folder, *params)
            filename, old, new = IDLE[name]
            config = folder / filename
            text = config.read_text()
            if text.count(old) != 1:
                raise ValueError(f"{name} upstream template changed")
            config.write_text(text.replace(old, new))
            return cmd

        return write

    try:
        ADAPTERS.update({name: tuned(name) for name in PRODUCTS})
        yield
    finally:
        ADAPTERS.update(previous)


def compare(args, plan):
    import m8
    from m8_report import audit

    flags = [
        "--profile",
        "extended",
        "--cases",
        *plan["cases"],
        "--rate",
        str(plan["rate"]),
        "--output",
        str(args.output),
    ]
    cfg, _, _, _ = m8.parse(flags + (["--resume"] if args.resume else []))
    if len(list(m8.matrix(cfg))) != plan["samples"]:
        raise ValueError("comparison matrix changed")
    with tuned_adapters() if args.task == "tuned" else contextlib.nullcontext():
        m8.cycle(cfg, args.output, args.resume)
    audit(json.loads(args.output.read_text()))


def legacy(args, plan):
    if args.task == "steady":
        cmd = [
            HERE / "soak.py",
            "--continuous",
            "--proto",
            "h2",
            "--rate",
            str(plan["rate"]),
            "--cert-dir",
            args.output.with_suffix(".certs"),
        ]
    else:
        cmd = [HERE / "connections.py", "--capacity", "scaled", "--formal", "--probe-rate", str(plan["rate"])]
    # The original runner owns its lock, signal handlers and validated checkpoint.
    cmd += ["--profile", "extended", "--output", args.output]
    if args.resume:
        cmd += ["--resume"]
    os.execv(sys.executable, [sys.executable, "-B", *map(str, cmd)])


def run_test(script, log):
    with (
        log.open("xb") as stream,
        subprocess.Popen(
            [sys.executable, "-B", ROOT / "tests" / script],
            cwd=ROOT,
            start_new_session=True,
            stdout=stream,
            stderr=subprocess.STDOUT,
        ) as proc,
    ):
        try:
            code = proc.wait(timeout=60)
        except BaseException:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            raise
        if code:
            raise RuntimeError(f"{script} failed, inspect {log}")
    return digest(log)


def failure(out, data):
    rows = data["rows"]
    rounds = data["plan"]["samples"]
    if len(rows) > rounds:
        raise ValueError("extra rounds")
    for i, row in enumerate(rows):
        if row["round"] != i or set(row["logs"]) != {"proxy.py", "reload.py"}:
            raise ValueError("incomplete failure round")
        for log in row["logs"].values():
            if digest(out.parent / log["path"]) != log["sha256"]:
                raise ValueError("corrupt test log")
    while len(rows) < rounds:
        row = {"round": len(rows), "started": stamp(), "logs": {}}
        data["active"] = row
        checkpoint(out, data)
        for script in ("proxy.py", "reload.py"):
            path = out.with_suffix(f".{len(rows)}.{len(data['interrupted'])}.{script}.log")
            row["logs"][script] = {"path": path.name}
            checkpoint(out, data)
            row["logs"][script]["sha256"] = run_test(script, path)
            checkpoint(out, data)
        row["finished"] = stamp()
        rows.append(data.pop("active"))
        checkpoint(out, data)


def memory(out, data, folder):
    import capacity as cap

    plan, work = data["plan"], Path(os.environ["KUBIO_WORK"]).resolve()
    cpus = plan["affinity"][:6]
    if len(cpus) != 6:
        raise ValueError("six logical CPUs required")
    budget = cap.budget("h1_idle", plan["held"], scaled=True)
    meta = {
        "affinity": cpus,
        "fd_limit": plan["fd_limit"],
        "warmup_s": 15,
        "seconds": 60,
        "rate": plan["rate"],
        "somaxconn": int(Path("/proc/sys/net/core/somaxconn").read_text()),
        "ephemeral_range": list(map(int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split())),
    }
    problem = cap.preflight(budget, meta, cap.available_kib())
    if problem:
        raise ValueError(problem)
    certs = out.with_suffix(".certs")
    if not certs.exists() and "certificate_sha256" not in data:
        certs.mkdir(mode=0o700)
        cap.openssl(certs)
    cert = digest(certs / "leaf.pem")
    if data.setdefault("certificate_sha256", cert) != cert:
        raise ValueError("different memory-test certificate")
    for name in ("leaf.pem", "leaf.key"):
        (folder / name).symlink_to(certs / name)
    (folder / "load").symlink_to(work / "load")
    bins = {"kubio": os.environ["KUBIO"]}
    os.sched_setaffinity(0, cpus[2:5])
    with cap.process([work / "capacity-origin"], folder, cpus[5:]) as origin:
        if not select.select([origin.stdout], [], [], 4)[0]:
            raise TimeoutError("origin startup")
        address, port = origin.stdout.readline().decode().strip().split(":")
        if address != cap.IP:
            raise ValueError("non-loopback origin")
        http, https = cap.ports(2)
        name, text = cap.config(
            "kubio",
            http,
            https,
            int(port),
            capacity=True,
            slots=budget["kubio_slots"],
            max_in_flight=budget["kubio_max_in_flight"],
        )
        cfg = folder / name
        cfg.write_text(text)
        with cap.process([bins["kubio"], "run", "-c", cfg], folder, cpus[:2]) as server:
            data["active"] = active = {"pid": server.pid, "config": text, "started": stamp(), "cycles": []}
            checkpoint(out, data)
            pids = {"server": server.pid, "holder": os.getpid(), "origin": origin.pid}
            signal.signal(signal.SIGALRM, cap.deadline)
            for i in range(plan["samples"]):
                row = {
                    "round": i,
                    "server": "kubio",
                    "mode": "h1_idle",
                    "count": plan["held"],
                    "budget": budget,
                    "started": stamp(),
                }
                active["cycles"].append(row)
                signal.alarm(cap.DEADLINE_S)
                try:
                    cap.trial(folder, bins, meta, row, server, origin, cfg, http, https, int(port))
                    checkpoint(out, data)
                    time.sleep(plan["rest_s"])
                    row["rested"] = cap.snapshot(pids, http, int(port))
                    if row["rested"]["front_tcp"] or row["rested"]["held"]:
                        raise ValueError("held resources after rest")
                    row["rested"]["pss_kib"] = int(
                        next(
                            line.split()[1]
                            for line in Path(f"/proc/{server.pid}/smaps_rollup").read_text().splitlines()
                            if line.startswith("Pss:")
                        )
                    )
                    row["finished"] = stamp()
                finally:
                    signal.alarm(0)
                    checkpoint(out, data)
    data["rows"].append(data.pop("active"))


def local(args, plan):
    with exclusive():
        data = restore(args.output, {"plan": plan}, args.resume)
        interrupted = data.setdefault("interrupted", [])
        if "active" in data:
            interrupted.append(data.pop("active"))
        if args.task == "memory" and data["rows"]:
            raise ValueError("unexpected completed memory run")
        checkpoint(args.output, data)
        try:
            if args.task == "failure":
                failure(args.output, data)
            else:
                with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as folder:
                    memory(args.output, data, Path(folder))
            data.update(complete=True, finished=stamp())
        except BaseException as error:
            if "active" in data:
                data["active"].update(error=repr(error), stopped=stamp())
            raise
        finally:
            checkpoint(args.output, data)


def main(argv=None):
    args = parse(argv)
    plan = manifest(args)
    check_plan(args, plan)
    if args.dry_run:
        return
    for name, executable in plan["executables"].items():
        if name in PRODUCTS:
            os.environ[name.upper()] = executable["path"]
    os.environ.pop("SSLKEYLOGFILE", None)
    os.environ.pop("TOKIO_WORKER_THREADS", None)
    if args.task in COMPARISON:
        compare(args, plan)
    elif args.task in ("steady", "connections"):
        legacy(args, plan)
    else:
        local(args, plan)


if __name__ == "__main__":
    main()
