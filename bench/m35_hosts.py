"""M35. Generate sealed isolated-host jobs. Never discover or start remote hosts."""

import argparse
import contextlib
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import m22_hosts as prev
import m35_hosts_mix as mix
import m35_hosts_run as run
from m11_cpu import CPU, _expand, limits
from m22_hosts import BOOT, NS, check, digest, write

HERE = Path(__file__).resolve().parent
EXAMPLE = HERE / "results/m35/hosts.example.json"
LOOP = "127.0.0.1"
ROLES = ("client", "proxy", "origin", "auth")
SLOT = 30


def unique(pairs):
    d = dict(pairs)
    check(len(d) == len(pairs), "duplicate field")
    return d


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def valid_hash(h):
    check(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h), "expected SHA256")


def validate(m, practice):
    check(re.fullmatch("[a-zA-Z0-9_-]{6,48}", m["run"]), "run ID")
    check(
        type(m["clock_uncertainty_ms"]) in (float, int)
        and 0 < m["clock_uncertainty_ms"] <= 2,
        "UTC uncertainty <=2 ms",
    )
    check(
        m["service_rps"] in (50, 100) and type(m["service_rps"]) is int,
        "fixed service rate",
    )
    check(
        all(type(m[k]) is bool for k in ("approved", "isolated", "historical")),
        "policy",
    )
    if practice:
        check(
            m["run"] == "local-practice"
            and not m["approved"]
            and not m["isolated"]
            and not m["historical"]
            and all(
                m[k] is None
                for k in ("clock_evidence_sha256", "hardware_evidence_sha256")
            ),
            "local practice only",
        )
    else:
        check(m["run"] != "local-practice", "reserved practice name")
        if m["approved"]:
            check(
                m["isolated"] and m["run"] != "example-only",
                "explicit isolation and run ID",
            )
            for key in ("hardware_evidence_sha256", "clock_evidence_sha256"):
                valid_hash(m[key])
    for k in ("cert_sha256", "session_seed_sha256"):
        valid_hash(m[k])
    binaries = m["proxy"]["builds"]
    for k in "KXAR" if m["historical"] else "KX":
        valid_hash(binaries[k])
    check(len(set(binaries.values())) == len(binaries), "reused product digest")
    endpoints = set()
    for i, role in enumerate(ROLES):
        h = m[role]
        valid_hash(h["boot_sha256"])
        check(
            h["ip"] == LOOP
            if practice
            else isinstance(h["ip"], str)
            and any(ipaddress.IPv4Address(h["ip"]) in block for block in prev.BLOCKS),
            "IPv4 fixture range",
        )
        width = {"origin": 2, "proxy": 2, "auth": 1, "client": 1 if practice else 4}[
            role
        ]
        cpus = h["cpus"]
        check(
            len(cpus) == width
            and cpus == sorted(set(cpus))
            and all(type(x) is int and x >= 0 for x in cpus),
            "CPU allocation",
        )
        if role != "proxy":
            valid_hash(h["python_sha256"])
        if role in ("client", "origin"):
            valid_hash(h["sha256"])
        for key in {
            "client": [],
            "origin": ["port", "second_port"],
            "proxy": ["port", "http_port"],
            "auth": ["port"],
        }[role]:
            port = h[key]
            check(
                type(port) is int
                and 1024 <= port <= 65535
                and (h["ip"], port) not in endpoints,
                "port or collision",
            )
            endpoints.add((h["ip"], port))
        for name in ROLES[:i]:
            other = m[name]
            same = h["ip"] == other["ip"]
            check(
                same == (h["boot_sha256"] == other["boot_sha256"]),
                "IP/boot disagreement",
            )
            if same:
                check(practice or name != "client", "separate the generator")
                check(set(cpus).isdisjoint(other["cpus"]), "overlap")
    check(
        m["auth"]["ip"] == m["origin"]["ip"],
        "auth runs on origin host with reserved CPU",
    )
    if practice:
        return "loopback"
    if not m["approved"]:
        return "not-approved"
    return (
        "partial-two-attested"
        if m["origin"]["ip"] == m["proxy"]["ip"]
        else "three-attested"
    )


def sequence(history, practice=False):
    if practice:
        return [("practice", "F", "K"), ("practice", "S", "K")]
    seq = [("direct", c, "direct") for c in "FWH"]
    seq.extend(("repeat", c, "K") for c in "FWH" for _ in range(2))
    seq.extend(("main", c, a) for c in "FWH" for a in "XKKXKXXK")
    if history:
        seq.extend(("baseline", c, a) for c in "FWH" for a in "AXXAXAAX")
        seq.extend(
            ("compiler", c, a) for c in "FWH" for p in ("RAX", "AXR", "XRA") for a in p
        )
    return seq + [("service", "S", "K")]


def inputs():
    return {
        p.name: digest(p)
        for p in [
            *[
                HERE / name
                for name in (
                    "m35_hosts.py",
                    "m35_hosts_mix.py",
                    "m35_hosts_run.py",
                    "m22_hosts.py",
                    "m22bind.patch",
                    "m22load.patch",
                    "m20_counts.py",
                    "m10_resources.py",
                    "m11_cpu.py",
                    "m22_report.py",
                )
            ],
            mix.EXAMPLE / "orders.toml.in",
            mix.EXAMPLE / "workload.py",
        ]
    }


def campaign(m, practice=False):
    topology = validate(m, practice)
    zero = (
        int(
            dt.datetime.strptime(m["window_utc"], "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=dt.UTC)
            .timestamp()
        )
        * NS
    )
    jobs = []
    base = {
        "schema": "m35-hosts/1",
        "manifest_sha256": fingerprint(m),
        "topology": topology,
        "inputs": inputs(),
        "clock_uncertainty_ms": m["clock_uncertainty_ms"],
    }
    for index, (group, case, arm) in enumerate(sequence(m["historical"], practice), 1):
        service = case == "S"
        hosts = {}
        for role in ROLES:
            if (role == "auth" and not service) or (
                role == "proxy" and arm == "direct"
            ):
                continue
            spec = dict(m[role])
            if role == "proxy":
                spec["sha256"] = spec.pop("builds")[arm]
            elif service:
                spec["sha256"] = spec["python_sha256"]
            hosts[role] = spec
        toml = None
        if "proxy" in hosts:
            toml = mix.config(m) if service else prev.config(m)
        rate = m["service_rps"] if service else 12000 if case == "F" else 0
        jobs.append(
            dict(
                base,
                id=f"{m['run']}-{index:03d}",
                case=case,
                arm=arm,
                group=group,
                model="scheduled" if rate else "closed",
                rate=rate,
                planned=3 * rate,
                connections={"F": 32, "H": 32, "W": 128, "S": 4}[case],
                separate_sse=int(service),
                proxy_toml=toml,
                config_sha256=fingerprint(toml),
                roles=hosts,
                start_ns=zero + (index - 1) * (9 if practice else SLOT) * NS,
                setup_max_s=5 if practice else 18,
                warmup_s=1,
                warmup_in_setup=True,
                score_s=3,
                close_s=2,
                reserve_s=2,
                cap_s=12 if practice else 25,
            )
        )
    return {
        "id": m["run"],
        "topology": topology,
        "jobs": jobs,
        "elapsed_cap_s": 23 if practice else len(jobs) * SLOT,
    }


def attest(m, proof):
    # Boot hashes catch shared kernels, not two VMs pinned on one machine.
    # Require separately reviewed infrastructure & clock reports. Their
    # truthfulness is outside the software's ability to establish.
    check(m["approved"] and proof, "operator evidence directory required")
    for key in ("hardware", "clock"):
        path = proof / f"{key}.json"
        check(digest(path) == m[key + "_evidence_sha256"], "proof digest")
        report = read(path)
        check(
            report["run"] == m["run"]
            and report["verified"] is True
            and report["source"],
            "unconfirmed evidence",
        )
        hosts = {r: m[r]["boot_sha256"] for r in ROLES}
        check(report["boot"] == hosts, "evidence from other machine")
        if key == "clock":
            check(
                all(
                    0 < report["error_ms"][r] <= m["clock_uncertainty_ms"]
                    for r in ROLES
                ),
                "UTC report",
            )
        else:
            for name in ROLES:
                for other in ROLES:
                    same = report["physical"][name] == report["physical"][other]
                    check(
                        same == (hosts[name] == hosts[other]),
                        "same machine for distinct roles",
                    )


def export_jobs(plan, folder):
    folder.mkdir(mode=0o700)
    write(folder / "campaign.json", plan)
    for job in plan["jobs"]:
        d = folder / job["id"]
        d.mkdir(mode=0o700)
        if job["proxy_toml"] is not None:
            (d / "kubio.toml").write_text(job["proxy_toml"])
        for name, r in job["roles"].items():
            write(d / f"{name}.input.json", {"host": r, "role": name, "job": job})


def siblings(cpu):
    return sorted(
        _expand((CPU / f"cpu{cpu}/topology/thread_siblings_list").read_text().strip())
    )


def identify(job, role, binary):
    spec = job["roles"][role]
    check(digest(BOOT) == spec["boot_sha256"], "boot identity")
    check(
        digest(binary) == spec["sha256"] and os.access(binary, os.X_OK), "wrong binary"
    )
    check(set(spec["cpus"]) <= os.sched_getaffinity(0), "CPU unavailable")
    groups = [siblings(c) for c in spec["cpus"]]
    validate_groups(job, role, groups)
    return {
        "role": role,
        "host": spec,
        "binary": str(binary),
        "sibling_groups": groups,
        "hz": os.sysconf("SC_CLK_TCK"),
        "kernel": os.uname().release,
        "limits": limits(os.getpid()),
    }


def validate_groups(job, role, groups):
    spec = job["roles"][role]
    busy = {
        c
        for name, h in job["roles"].items()
        if name != role and spec["ip"] == h["ip"]
        for c in h["cpus"]
    }
    for cpu, group in zip(spec["cpus"], groups, strict=True):
        check(cpu in group and busy.isdisjoint(group), "overlap of physical cores")
        busy.update(group)


def entry(m, job, role, binary, out, source, dry, execute_id):
    local = job["topology"] == "loopback"
    check(local or m["approved"], "unapproved")
    check(role in job["roles"], "wrong role")
    out.mkdir(exist_ok=True, mode=0o700)
    pre = out / f"{role}.plan.json"
    dest = out / f"{role}.json"
    record = {"plan": job, "identity": identify(job, role, binary)}
    with tempfile.TemporaryDirectory(
        dir=os.environ["KUBIO_WORK"], prefix="mh."
    ) as temp:
        base = Path(temp)
        if job["case"] == "S":
            mix.stage(base, source, role, m)
            write(base / "fixture.json", m)
        if role == "proxy":
            (base / "kubio.toml").write_text(job["proxy_toml"])
        if dry:
            write(pre, record)
            return
        check(execute_id == job["id"] and record == read(pre), "dry-run changed")
        check(
            not dest.exists() and not (out / f"{role}.log").exists(),
            "new evidence required",
        )
        if role == "client":
            check(not any(out.glob("tickets*")), "fresh ticket file")
        seconds = (job["start_ns"] - time.time_ns()) / NS
        check(
            (4.1 if local else 5.5) <= seconds <= job["setup_max_s"],
            "late or early start",
        )
        run.launch(role, base, out, record)


def merge(job, out):
    expected = {f"{r}{s}" for r in job["roles"] for s in (".plan.json", ".json")}
    check(
        {p.name for p in out.glob("*.json")} == expected, "extra or missing role/plan"
    )
    rows = {}
    for role, host in job["roles"].items():
        row = rows[role] = read(out / f"{role}.json")
        seal = read(out / f"{role}.plan.json")
        ident = row["identity"]
        check(
            seal == {"plan": job, "identity": ident}
            and row["plan"] == job
            and ident["role"] == role
            and ident["host"] == host
            and row.get("complete") is True
            and row["live_sha256"] == host["sha256"]
            and row["exit"] == run.exit_code(role, job["case"])
            and 3 < row["elapsed_s"] <= job["cap_s"],
            "different plan, binary, incomplete record or exit",
        )
        validate_groups(job, role, ident["sibling_groups"])
        check(
            row["finished_ns"] >= row["last"]["utc"]
            and row["started_ns"] < row["first"]["utc"]
            and 0 < job["start_ns"] - row["started_ns"] <= job["setup_max_s"] * NS
            and row["finished_ns"] <= job["start_ns"] + 7 * NS
            and abs((row["finished_ns"] - row["started_ns"]) / NS - row["elapsed_s"])
            < 0.002,
            "outside role window",
        )
    return run.combine(job, out, rows)


def verify(plan, folder):
    check(
        {d.name for d in folder.iterdir() if d.is_dir()}
        == {j["id"] for j in plan["jobs"]},
        "full campaign missing or extra jobs",
    )
    results = [merge(j, folder / j["id"]) for j in plan["jobs"]]
    return {"id": plan["id"], "topology": plan["topology"], "windows": results}


def practice(spec, folder, dry):
    # Local-only path. Input cannot supply a target or bypass external approval.
    check(spec == read(EXAMPLE), "use the unmodified offline example")
    work = Path(os.environ["KUBIO_WORK"])
    paths = {
        "origin": Path(
            os.getenv("M35_ORIGIN", work / "origin20-target/release/rust-origin")
        ).resolve(),
        "client": Path(os.getenv("M35_LOAD", work / "m22load")).resolve(),
        "proxy": Path(os.environ["KUBIO"]).resolve(),
    }
    cpus = {
        tuple(siblings(i)): i for i in sorted(os.sched_getaffinity(0), reverse=True)
    }
    check(len(cpus) >= 6, "practice needs six physical cores")
    groups = iter(sorted(cpus.values()))
    for name, count in zip(ROLES, [1, 2, 2, 1], strict=True):
        spec[name].update(
            ip=LOOP, boot_sha256=digest(BOOT), cpus=[next(groups) for _ in range(count)]
        )
        if name != "proxy":
            spec[name]["python_sha256"] = digest(Path(sys.executable))
    spec["proxy"]["builds"]["K"] = digest(paths["proxy"])
    for name in ("origin", "client"):
        spec[name]["sha256"] = digest(paths[name])
    spec["run"] = "local-practice"
    preview = campaign(spec, True)
    seal = {
        "inputs": inputs(),
        "manifest": spec,
        "phases": [j["case"] for j in preview["jobs"]],
        "limit_s": preview["elapsed_cap_s"],
    }
    if dry:
        folder.mkdir(mode=0o700)
        write(folder / "dry.json", seal)
        return seal
    check(
        read(folder / "dry.json") == seal and not (folder / "actual.json").exists(),
        "repeat dry run in new directory",
    )
    started = time.monotonic()
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        material = Path(tmp) / "fixture"
        spec.update(mix.material(material))
        with contextlib.ExitStack() as stack:
            for h, key in [
                ("proxy", "port"),
                ("proxy", "http_port"),
                ("origin", "port"),
                ("origin", "second_port"),
                ("auth", "port"),
            ]:
                sock = stack.enter_context(socket.socket())
                sock.bind((LOOP, 0))
                spec[h][key] = sock.getsockname()[1]
        spec["window_utc"] = dt.datetime.fromtimestamp(
            int(time.time()) + 6, dt.UTC
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        plan = campaign(spec, True)
        write(folder / "actual.json", spec)
        for number, job in enumerate(plan["jobs"], 1):
            out = folder / job["id"]
            out.mkdir(mode=0o700)
            cmds = []
            for role in job["roles"]:
                binary = (
                    Path(sys.executable).resolve()
                    if job["case"] == "S" and role != "proxy"
                    else paths[role]
                )
                entry(spec, job, role, binary, out, material, True, None)
                cmds.append(
                    [
                        sys.executable,
                        "-B",
                        str(Path(__file__).resolve()),
                        str(folder / "actual.json"),
                        "--practice-worker",
                        str(material),
                        "--job",
                        str(number),
                        "--role",
                        role,
                        "--binary",
                        str(binary),
                        "--out",
                        str(folder),
                        "--execute-id",
                        job["id"],
                    ]
                )
            prev.wait_at(job["start_ns"] - 4800 * prev.MS)
            processes = []
            try:
                for cmd in cmds:
                    processes.append(subprocess.Popen(cmd, stdout=subprocess.DEVNULL))
                for p in processes:
                    check(
                        p.wait(timeout=max(0.01, started + 22 - time.monotonic())) == 0,
                        "practice failure",
                    )
            finally:
                for p in processes:
                    if p.poll() is None:
                        p.terminate()
                        p.wait(timeout=2)
            merge(job, out)
    return verify(plan, folder)


def audit(folder):
    actual = read(folder / "actual.json")
    plan = campaign(actual, True)
    dry = read(folder / "dry.json")
    check(
        dry["inputs"] == inputs()
        and dry["limit_s"] == 23
        and dry["phases"] == ["F", "S"],
        "practice tools",
    )
    for role in ROLES:
        for k, v in actual[role].items():
            if k not in ("port", "http_port", "second_port"):
                check(dry["manifest"][role][k] == v, "different input after dry run")
    return verify(plan, folder)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest", type=Path)
    p.add_argument("--job", type=int)
    p.add_argument("--role", choices=ROLES)
    p.add_argument("--binary", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--fixture", type=Path)
    p.add_argument("--proof", type=Path)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--practice-worker", type=Path, help=argparse.SUPPRESS)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--generate", type=Path)
    g.add_argument("--merge", type=Path)
    g.add_argument("--verify-all", type=Path)
    g.add_argument("--execute-id")
    g.add_argument("--practice", type=Path)
    g.add_argument("--audit-practice", type=Path)
    g.add_argument("--new-fixture", type=Path)
    args = p.parse_args()
    os.umask(0o077)
    m = read(args.manifest)
    if args.practice:
        return practice(m, args.practice, args.dry_run)
    if args.audit_practice:
        return audit(args.audit_practice)
    if args.new_fixture:
        return mix.material(args.new_fixture)
    local = args.practice_worker is not None
    plan = campaign(m, local)
    if args.generate:
        export_jobs(plan, args.generate)
        return {"generated": len(plan["jobs"]), "budget_s": plan["elapsed_cap_s"]}
    if not local and (args.role or args.merge or args.verify_all):
        attest(m, args.proof)
    if args.verify_all:
        check(m["approved"] and not local, "approved manifests only")
        return verify(plan, args.verify_all)
    if args.job is None:
        check(
            args.dry_run and not args.role and not args.execute_id and not args.merge,
            "select --job or --dry-run",
        )
        return plan
    check(1 <= args.job <= len(plan["jobs"]), "job number")
    job = plan["jobs"][args.job - 1]
    if args.merge:
        check(m["approved"] and not local, "approved manifests only")
        return merge(job, args.merge / job["id"])
    check(
        args.role
        and args.binary
        and args.out
        and args.dry_run != bool(args.execute_id),
        "role, binary, out, and dry-run or execute-id",
    )
    entry(
        m,
        job,
        args.role,
        args.binary.resolve(),
        (args.out / job["id"]).resolve(),
        args.practice_worker or args.fixture,
        args.dry_run,
        args.execute_id,
    )
    return {
        "id": job["id"],
        "role": args.role,
        "phase": "preflight" if args.dry_run else "done",
    }


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True, indent=2))
