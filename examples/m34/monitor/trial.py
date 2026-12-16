"""Real loopback scrape of current risk and independent owner history, without notifications."""

import argparse
import contextlib
import hashlib
import http.client
import json
import re
import ssl
import subprocess
import sys
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PREVIOUS = ROOT / "examples/m33/monitor"
sys.path.insert(0, str(ROOT))
from examples.m33.monitor.trial import IP, MANUAL, check, paths, process, sha, tls

RECENT = "KubioCertificateRecentEntry:critical"
OVERFLOW = "KubioCertificateHistoryGap:overwritten"
RESTART = "KubioCertificateHistoryGap:restart"
MISSING = "KubioHistoryConsumerMissing"
TARGET = "manual.test"
CASES = {
    "H01": "Initial owner baseline at tail, healthy TLS, private state, aggregate only.",
    "H02": "Collection while critical fires M33 current risk and recent-entry alerts.",
    "H03": "Clearing current alert keeps recent entry until the observation window expires.",
    "H04": "Uncollected policy tightening and easing, healthy endpoints, recent-entry alert.",
    "H05": "Socket failure affects only history consumer; successful observation clears it.",
    "H06": "260 more changes, count surviving entries, surface global overwrite and clear.",
    "H07": "Fresh process, unchanged leaf, detect restart and clear, totals survive.",
}
# name, current risk, critical transitions (process), entries (owner), gaps, alerts
EXPECTED = {
    "initial": (0, 0, 0, 0, []),
    "control": (2, 1, 1, 0, [MANUAL, RECENT]),
    "clear": (0, 1, 1, 0, [RECENT]),
    "settled": (0, 1, 1, 0, []),
    "missed": (0, 2, 2, 0, [RECENT]),
    "expired": (0, 2, 2, 0, []),
    "failure": (0, 2, 2, 0, [MISSING]),
    "resume": (0, 2, 2, 0, []),
    "wrap": (0, 132, 130, 1, [OVERFLOW, RECENT]),
    "wrap_clear": (0, 132, 130, 1, []),
    "restart": (0, 0, 130, 2, [RESTART]),
    "restart_clear": (0, 0, 130, 2, []),
}


def plan(tools):
    files = [
        HERE / f
        for f in (
            "trial.py",
            "collect.py",
            "alerts.yml",
            "rules.test.yml",
            "prometheus.yml",
        )
    ]
    files += [PREVIOUS / f for f in ("trial.py", "collect.py", "alerts.yml")]
    files.append(ROOT / "tests/tls.py")
    return {
        "tools": {k: {"path": str(p), "sha256": sha(p)} for k, p in tools.items()},
        "files": {str(f.relative_to(ROOT)): sha(f) for f in files},
        "cap_s": 40,
        "estimated_s": {"prepare": 7, "observe": 13, "cleanup": 2},
        "contracts": CASES,
        "frames": {k: list(v) for k, v in EXPECTED.items()},
        "basis": "24h PEM, critical 48h or 30s. Each policy reload must commit once. Trigger at +260 after seq 4, oldest 9 leaves 128 critical entries. 250ms scrape/evaluation, 3s observation window (production 300s); sample within 5s, first discovery 10s. No external notifications.",
    }


def query(port):
    con = http.client.HTTPConnection(IP, port, timeout=1)
    try:
        params = urlencode(
            {
                "query": '{__name__=~"ALERTS|kubio:current_risk|kubio_history_.+|kubio_certificate_transitions_total"}'
            }
        )
        con.request("GET", "/api/v1/query?" + params)
        reply = con.getresponse()
        if reply.status != 200:
            return
        data = {"alerts": []}
        for item in json.load(reply)["data"]["result"]:
            labels = item["metric"]
            name = labels["__name__"]
            value = float(item["value"][1])
            suffix = (":" + labels["kind"]) if "kind" in labels else ""
            if name == "ALERTS":
                if labels["alertstate"] == "firing":
                    data["alerts"].append(labels["alertname"] + suffix)
            elif name == "kubio_certificate_transitions_total":
                if labels["risk"] == "critical":
                    data["transitions"] = value
            elif name == "kubio:current_risk":
                check("risk" not in data, "multiple current sites")
                data["risk"] = value
            else:
                data[name.removeprefix("kubio_history_") + suffix] = value
        data["alerts"].sort()
        return data
    finally:
        con.close()


def matches(label, sample):
    risk, transitions, entries, gaps, alerts = EXPECTED[label]
    return (
        sample
        and sample.get("risk") == risk
        and sample.get("transitions") == transitions
        and sample.get("entries_total:critical") == entries
        and sample.get("entries_total:unavailable") == 0
        and sample.get("gaps_total:restart") == int(gaps == 2)
        and sample.get("gaps_total:overwritten") == int(gaps >= 1)
        and sample.get("success") == int(label != "failure")
        and sample["alerts"] == sorted(alerts)
    )


def run(root, tools):
    start = time.monotonic()
    exe = tools["kubio"]
    data = {"kubio": sha(exe), "frames": {}, "tls": [], "operations": []}
    plain, https, node, port = tls.ports(4)
    tls.openssl(root)
    config = root / "site.toml"
    text = root / "text"
    state = root / "owner"
    text.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    statefile = state / "history.json"
    history = text / "kubio_history.prom"

    def command(*args, fail=False):
        code = subprocess.run(
            args, check=False, cwd=root, capture_output=True, timeout=5
        ).returncode
        check((code != 0) == fail, "local command failure")

    def configure(critical, initial=False):
        config.write_text(f"""[server]
http_listen="{IP}:{plain}"
https_listen="{IP}:{https}"
[server.certificate_alerts]
warning_seconds={259200 if critical else 60}
critical_seconds={172800 if critical else 30}
[[site]]
host="{TARGET}"
tls={{cert="leaf.pem",key="leaf.key"}}
[[site.route]]
respond={{status=200,body="ok"}}
""")
        if not initial:
            command(exe, "reload", "-c", config)
            data["operations"].append([time.time_ns() // 1_000_000, sha(config)])
        data["critical_config" if critical else "normal_config"] = sha(config)

    def check_tls():
        with tls.tls(https, TARGET, root / "ca.pem") as sock:
            data["tls"].append(
                {
                    "verified_full": not sock.session_reused,
                    "leaf": hashlib.sha256(sock.getpeercert(True)).hexdigest(),
                    "ttl": ssl.cert_time_to_seconds(sock.getpeercert()["notAfter"])
                    - int(time.time()),
                }
            )
        return True

    def collect(init=False, fail=False):
        for folder in (PREVIOUS, HERE):
            args = [
                sys.executable,
                "-B",
                folder / "collect.py",
                "--directory",
                text,
                "--kubio",
                exe,
            ]
            if folder == HERE:
                args.extend(["--state", state])
                if init:
                    args.append("--init")
            bad = fail and folder == HERE
            command(*args, "-c", root / "missing" if bad else config, fail=bad)
        record = json.loads(statefile.read_bytes())
        check(not record["pending"], "pending publish")
        raw = history.read_text()
        check(
            not re.search(r"\.test|[a-f0-9]{32}|-----BEGIN|\.toml|cursor", raw),
            "public label",
        )
        data["permissions"] = [
            p.stat().st_mode & 0o777 for p in [state, statefile, history]
        ]
        return record["current"]

    def observe(name, row):
        def ready():
            sample = query(port)
            return (
                sample
                if matches(name, sample)
                and sample["last_success_seconds"] == row["success"] / 1000
                else None
            )

        sample = tls.wait_for(ready, seconds=10 if name == "initial" else 5)
        data["frames"][name] = {
            "snapshot": sample,
            "observed_ms": time.time_ns() // 1_000_000,
            "owner": row,
        }

    cfg = root / "prometheus.yml"
    cfg.write_text(
        (HERE / "prometheus.yml")
        .read_text()
        .replace("../../m33/monitor/alerts.yml", "m33.yml")
        .replace("127.0.0.1:19100", f"{IP}:{node}")
        .replace("10s", "250ms")
        .replace("3s", "200ms")
        .replace("5s", "250ms")
    )
    (root / "m33.yml").write_bytes((PREVIOUS / "alerts.yml").read_bytes())
    rules = root / "alerts.yml"
    rules.write_text((HERE / "alerts.yml").read_text().replace("< 300)", "< 3)"))
    data.update(prometheus_config=sha(cfg), rules=sha(rules))
    configure(False, initial=True)
    with contextlib.ExitStack() as stack:
        server = [exe, "run", "-c", config]
        with process(root, server):
            tls.wait_for(check_tls, seconds=3)
            row = collect(init=True)
            stack.enter_context(
                process(
                    root,
                    [
                        tools["node_exporter"],
                        "--collector.disable-defaults",
                        "--web.disable-exporter-metrics",
                        "--collector.textfile",
                        f"--collector.textfile.directory={text}",
                        f"--web.listen-address={IP}:{node}",
                    ],
                )
            )
            stack.enter_context(
                process(
                    root,
                    [
                        tools["prometheus"],
                        f"--config.file={cfg}",
                        f"--web.listen-address={IP}:{port}",
                        f"--storage.tsdb.path={root / 'db'}",
                        "--storage.tsdb.retention.time=1h",
                    ],
                )
            )
            observe("initial", row)
            configure(True)
            observe("control", collect())
            configure(False)
            row = collect()
            observe("clear", row)
            observe("settled", row)
            configure(True)
            check_tls()
            configure(False)
            row = collect()
            observe("missed", row)
            observe("expired", row)
            observe("failure", collect(fail=True))
            observe("resume", collect())
            for _ in range(130):
                configure(True)
                configure(False)
            row = collect()
            observe("wrap", row)
            observe("wrap_clear", row)
        with process(root, server):
            tls.wait_for(check_tls, seconds=3)
            row = collect()
            observe("restart", row)
            observe("restart_clear", row)
    data["duration"] = round(time.monotonic() - start, 3)
    return data


def evaluate(data):
    check(
        0 < data["duration"] <= 40 and data["permissions"] == [0o700, 0o600, 0o600],
        "budget or permissions",
    )
    check(
        len(data["tls"]) == 3
        and len({s["leaf"] for s in data["tls"]}) == 1
        and all(s["verified_full"] and 30 < s["ttl"] <= 86400 for s in data["tls"]),
        "TLS",
    )
    ops = data["operations"]
    check(
        [sha for _, sha in ops]
        == [data["critical_config"], data["normal_config"]] * 132,
        "switch count",
    )
    rows = data["frames"]
    check(set(rows) == set(EXPECTED), "frame count")
    run = rows["initial"]["owner"]["cursor"].split(":")[0]
    check(
        rows["settled"]["observed_ms"]
        <= ops[2][0]
        <= ops[3][0]
        <= rows["missed"]["owner"]["success"],
        "missed window",
    )
    check(rows["failure"]["owner"] == rows["expired"]["owner"], "failure advanced")
    check(
        rows["missed"]["owner"]["observed"]["critical"]
        != rows["control"]["owner"]["observed"]["critical"],
        "missed observation",
    )
    for name, seq in zip(
        EXPECTED, [0, 1, 2, 2, 4, 4, 4, 4, 264, 264, 0, 0], strict=True
    ):
        entry = rows[name]
        current, s = entry["owner"], entry["snapshot"]
        current_run, delivery = current["cursor"].split(":")
        check(
            (current_run != run) == name.startswith("restart") and int(delivery) == seq,
            "cursor",
        )
        check(matches(name, s), "rule outcome")
        check(s["last_success_seconds"] == current["success"] / 1000, "fresh sample")
        for k, count in current["counts"].items():
            family = "gaps" if k in ("restart", "overwritten") else "entries"
            check(
                s[family + "_total:" + k] == count
                and s[family + "_observed_seconds:" + k]
                == current["observed"][k] / 1000,
                "publication",
            )
    return {
        "passed": list(CASES),
        "missed_entry_delta": rows["missed"]["snapshot"]["entries_total:critical"]
        - rows["settled"]["snapshot"]["entries_total:critical"],
        "retained_critical": 128,
        "global_missing": 4,
        "duration": data["duration"],
    }


def audit(path):
    d = json.loads(path.read_bytes())
    spec = json.loads(path.with_suffix(".plan.json").read_bytes())
    check(
        spec["contracts"] == CASES
        and spec["frames"] == {k: list(v) for k, v in EXPECTED.items()}
        and spec["tools"]["kubio"]["sha256"] == d["kubio"],
        "plan",
    )
    for f, h in spec["files"].items():
        check(sha(ROOT / f) == h, "source")
    result = evaluate(d)
    for frame in ("missed", "failure", "wrap", "restart"):
        altered = deepcopy(d)
        altered["frames"][frame]["snapshot"]["alerts"] = []
        try:
            evaluate(altered)
        except ValueError:
            continue
        raise ValueError("undetected missing alert")
    return dict(result, mutations=4)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--kubio", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--audit", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit), sort_keys=True))
        return
    tools = paths(args.kubio)
    setup = plan(tools)
    spec = args.output.with_suffix(".plan.json")
    if args.dry_run:
        with spec.open("x") as f:
            json.dump(setup, f, indent=2, sort_keys=True)
            f.write("\n")
        print(json.dumps(setup["estimated_s"]))
        return
    check(
        not args.output.exists() and setup == json.loads(spec.read_bytes()),
        "dry-run required",
    )
    with tempfile.TemporaryDirectory() as d:
        data = run(Path(d), tools)
    with args.output.open("x") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    print(json.dumps(audit(args.output), sort_keys=True))


if __name__ == "__main__":
    main()
