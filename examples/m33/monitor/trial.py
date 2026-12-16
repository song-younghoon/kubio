"""Local Kubio → private textfile → node_exporter → Prometheus. No alert receiver."""

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from copy import deepcopy
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "tests"))
import tls

IP = "127.0.0.1"
RULES = HERE / "alerts.yml"
TESTS = HERE / "rules.test.yml"
COLLECTOR = HERE / "collect.py"
MANUAL = "KubioManualReplacement"
LOST = "KubioCollectionMissing"
CASES = {
    "P01": "Only an owner-controlled textfile is published. The private socket stays private.",
    "P02": "Prometheus scrapes the exact collector output and fires one manual critical alert.",
    "P03": "A different site in the same slot starts a different alert without carrying old state.",
    "P04": "Clearing the manual risk clears both alert and stale series.",
    "P05": "A three-second local incident between collections increments the cumulative series.",
    "P06": "An unavailable socket publishes a failure, preserving the last good time.",
    "P07": "A stale success timestamp invalidates the snapshot and fires collection loss.",
    "P08": "An empty file does not count as healthy. Fresh collection resolves the alert.",
}


def check(condition, code):
    if not condition:
        raise ValueError(code)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def paths(kubio):
    prom = Path(os.environ["PROMETHEUS"]).resolve(strict=True)
    return {
        "kubio": kubio.resolve(strict=True),
        "prometheus": prom,
        "node_exporter": Path(
            os.environ.get("NODE_EXPORTER", prom.with_name("node_exporter"))
        ).resolve(strict=True),
        "promtool": Path(os.environ["PROMTOOL"]).resolve(strict=True),
    }


def plan(tools):
    return {
        "tools": {k: {"path": str(p), "sha256": sha(p)} for k, p in tools.items()},
        "files": {
            str(p.relative_to(ROOT)): sha(p)
            for p in [
                Path(__file__).resolve(),
                COLLECTOR,
                RULES,
                TESTS,
                HERE / "prometheus.yml",
                ROOT / "tests/tls.py",
            ]
        },
        "estimated_s": {"setup": 9, "collection_and_evaluation": 9, "cleanup": 2},
        "cap_s": 22,
        "contracts": CASES,
        "basis": "One-day leaf and 48h critical lead, then 30s lead. Exact single firing grade, no duplicate series, local-only. Poll fresh rule results. 3s +/- 400ms between collector calls, no clock changes.",
    }


def evaluate(d):
    check(
        d["duration"] <= 22
        and d["control_mode"] == 0o600
        and d["output_mode"] == 0o600,
        "permissions or wall",
    )
    frames = d["frames"]
    check(
        set(frames)
        == {"one", "other", "normal", "gap", "failure", "stale", "empty", "fresh"},
        "steps",
    )
    for key, e in frames.items():
        if key in ("one", "other"):
            expected = [MANUAL, "critical", "0", "manual", "0" if key == "one" else "1"]
            check(
                e["alerts"] == [expected] and e["risk"] == [[expected[-1], 2]], "manual"
            )
            check(0 < e["ttl"] <= 86400 and e["full_tls"], "certificate trust")
        elif key in ("failure", "stale", "empty"):
            check(
                e["alerts"] == [[LOST, "critical", None, None, None]]
                and e["risk"] == [],
                "collection",
            )
        else:
            check(
                e["alerts"] == []
                and e["risk"] == [["0" if key == "fresh" else "1", 0]],
                "clear",
            )
    check(
        frames["normal"]["critical_total"] + 1 == frames["gap"]["critical_total"],
        "short incident",
    )
    trip = d["between"]
    check([e["risk"] for e in trip] == ["critical", "normal"], "fault recovery")
    check(
        frames["normal"]["sample_ms"]
        < trip[0]["at_ms"]
        < trip[1]["at_ms"]
        < frames["gap"]["sample_ms"],
        "collector gap",
    )
    check(2600 <= trip[1]["at_ms"] - trip[0]["at_ms"] <= 3400, "duration")
    check(
        frames["failure"]["exit"] != 0
        and frames["gap"]["stamp"] == frames["failure"]["stamp"]
        and frames["failure"]["success"] == 0,
        "failure",
    )
    check(frames["stale"]["age"] > 30 and frames["empty"]["bytes"] == 0, "staleness")
    check(
        frames["fresh"]["success"] == 1
        and frames["fresh"]["stamp"] >= frames["failure"]["stamp"],
        "resume",
    )
    return {
        "passed": list(CASES),
        "short_ms": trip[1]["at_ms"] - trip[0]["at_ms"],
        "counter": [frames[k]["critical_total"] for k in ("normal", "gap")],
    }


def audit(path):
    d = json.loads(path.read_text())
    spec = json.loads(path.with_suffix(".plan.json").read_text())
    check(
        spec["contracts"] == CASES and spec["tools"]["kubio"]["sha256"] == d["kubio"],
        "plan",
    )
    for f, h in spec["files"].items():
        check(sha(ROOT / f) == h, "source")
    result = evaluate(d)
    mutations = {
        "missed collection failure": lambda t: t["frames"]["failure"].update(alerts=[]),
        "stale slot": lambda t: t["frames"]["other"]["alerts"][0].__setitem__(-1, "0"),
        "hidden short incident": lambda t: t["between"].pop(),
    }
    for label, tamper in mutations.items():
        t = deepcopy(d)
        tamper(t)
        try:
            evaluate(t)
        except ValueError:
            continue
        raise ValueError(label)
    return dict(result, mutations=list(mutations))


@contextlib.contextmanager
def process(root, cmd, stderr=subprocess.DEVNULL):
    with subprocess.Popen(
        cmd, cwd=root, stdout=subprocess.DEVNULL, stderr=stderr
    ) as child:
        try:
            yield
        finally:
            child.terminate()
            try:
                child.wait(2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise


def run(root, tools):
    start = time.monotonic()
    frames = {}
    data = {"kubio": sha(tools["kubio"]), "configs": [], "frames": frames}
    plain, https, node, port = tls.ports(4)
    config = root / "server.toml"
    directory = root / "text"
    directory.mkdir(mode=0o700)
    output = directory / "kubio.prom"
    exe = tools["kubio"]

    def configure(host, short=False):
        config.write_text(f"""[server]
http_listen="{IP}:{plain}"
https_listen="{IP}:{https}"
[server.certificate_alerts]
warning_seconds={60 if short else 259200}
critical_seconds={30 if short else 172800}
[[site]]
host="{host}"
tls={{cert="leaf.pem",key="leaf.key"}}
[[site.route]]
respond={{status=200,body="ok"}}
[[site]]
host="plain.test"
tls="off"
[[site.route]]
respond={{status=200,body="ok"}}
""")
        data["configs"].append(sha(config))
        if len(data["configs"]) > 1:
            subprocess.run(
                [exe, "reload", "-c", config],
                check=True,
                capture_output=True,
                timeout=3,
            )

    def collect(fail=False):
        cmd = [
            sys.executable,
            "-B",
            COLLECTOR,
            "-c",
            config if not fail else root / "missing.toml",
            "--directory",
            directory,
            "--kubio",
            exe,
        ]
        proc = subprocess.run(cmd, check=False, capture_output=True, timeout=5)
        check((proc.returncode != 0) == fail, "collector exit")
        value = output.read_text()
        check(
            ".test" not in value
            and "-----BEGIN" not in value
            and "fingerprint" not in value,
            "label scope",
        )
        return {
            "exit": proc.returncode,
            "sample_ms": time.time_ns() // 1_000_000,
            "stamp": int(
                re.search(r"kubio_collection_last_success_seconds (\d+)", value)[1]
            ),
            "success": int(re.search(r"kubio_collection_success (\d+)", value)[1]),
        }

    def query():
        conn = http.client.HTTPConnection(IP, port, timeout=1)
        try:
            from urllib.parse import urlencode

            params = urlencode(
                {
                    "query": 'ALERTS{alertstate="firing",alertname=~"Kubio.*"} or on(__name__) kubio:current_risk or on(__name__) kubio_certificate_transitions_total{risk="critical"} or on(__name__) kubio_collection_last_success_seconds or on(__name__) kubio_collection_success'
                }
            )
            conn.request("GET", "/api/v1/query?" + params)
            response = conn.getresponse()
            if response.status != 200:
                return None
            out = {"alerts": [], "risk": []}
            for series in json.load(response)["data"]["result"]:
                labels = series["metric"]
                name = labels["__name__"]
                if name == "ALERTS":
                    out["alerts"].append(
                        [
                            labels.get(k)
                            for k in [
                                "alertname",
                                "severity",
                                "site",
                                "source",
                                "assignment",
                            ]
                        ]
                    )
                else:
                    n = int(float(series["value"][1]))
                    if name == "kubio:current_risk":
                        out["risk"].append([labels["assignment"], n])
                    else:
                        out[name] = n
            out["critical_total"] = out.pop("kubio_certificate_transitions_total", None)
            return out
        finally:
            conn.close()

    def first_scrape():
        q = query()
        return q and q.get("kubio_collection_success") == 1

    def capture(label, row, alert=None, turn=None, counter=None):
        def state():
            q = query()
            if not q or [a[0] for a in q["alerts"]] != ([alert] if alert else []):
                return
            if turn is not None and [k for k, _ in q["risk"]] != [turn]:
                return
            if counter is not None and q["critical_total"] != counter:
                return
            if q.get("kubio_collection_success") != row.get("success") or q.get(
                "kubio_collection_last_success_seconds"
            ) != row.get("stamp"):
                return
            return q

        values = tls.wait_for(state, seconds=4)
        frames[label] = {
            **row,
            **values,
            "bytes": output.stat().st_size,
            "observed_ms": round(1000 * (time.monotonic() - start)),
        }

    def certificate(host):
        with tls.tls(https, host, root / "ca.pem") as sock:
            return {
                "full_tls": not sock.session_reused,
                "ttl": ssl.cert_time_to_seconds(sock.getpeercert()["notAfter"])
                - int(time.time()),
            }

    import ssl

    tls.openssl(root)
    host = "manual.test"
    other = "other.manual.test"
    configure(host)
    promcfg = root / "prometheus.yml"
    promcfg.write_text(
        (HERE / "prometheus.yml")
        .read_text()
        .replace("127.0.0.1:19100", f"{IP}:{node}")
        .replace("10s", "250ms")
        .replace("3s", "200ms")
        .replace("5s", "250ms")
    )
    (root / "alerts.yml").write_bytes(RULES.read_bytes())
    data["prometheus_config"] = sha(promcfg)

    log = root / "events"
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            process(
                root, [exe, "run", "-c", config], stack.enter_context(log.open("wb"))
            )
        )
        control = root / ".kubio/server.toml.sock"
        tls.wait_for(lambda: control.exists() and certificate(host), seconds=3)
        data["control_mode"] = control.stat().st_mode & 0o777
        first = collect()
        data["output_mode"] = output.stat().st_mode & 0o777
        stack.enter_context(
            process(
                root,
                [
                    tools["node_exporter"],
                    "--collector.disable-defaults",
                    "--web.disable-exporter-metrics",
                    "--collector.textfile",
                    f"--collector.textfile.directory={directory}",
                    f"--web.listen-address={IP}:{node}",
                ],
            )
        )
        stack.enter_context(
            process(
                root,
                [
                    tools["prometheus"],
                    f"--config.file={promcfg}",
                    f"--web.listen-address={IP}:{port}",
                    f"--storage.tsdb.path={root / 'db'}",
                    "--storage.tsdb.retention.time=1h",
                ],
            )
        )
        # Target discovery starts independently of scrape and rule intervals.
        tls.wait_for(first_scrape, seconds=10)
        data["first_scrape_seen_ms"] = round(1000 * (time.monotonic() - start))
        capture("one", dict(first, **certificate(host)), MANUAL, "0")
        configure(other)
        capture("other", dict(collect(), **certificate(other)), MANUAL, "1")
        configure(other, True)
        capture("normal", collect(), turn="1")
        before = frames["normal"]["critical_total"]
        # An actual policy change starts a three-second alert; the textfile
        # collector remains stopped while Prometheus keeps scraping its last file.
        configure(other)

        def between():
            rows = []
            for line in log.read_bytes().splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("event") == "certificate_risk" and event.get(
                    "generation"
                ) in (4, 5):
                    rows.append({k: event[k] for k in ["at_ms", "risk", "generation"]})
            return rows

        tls.wait_for(between, seconds=2)
        time.sleep(3)
        configure(other, True)
        data["between"] = tls.wait_for(
            lambda: len(between()) >= 2 and between(), seconds=2
        )
        capture("gap", collect(), turn="1", counter=before + 1)
        capture("failure", collect(True), LOST)
        row = collect()
        # Inject a stale textfile without adjusting the host clock.
        stamp = int(time.time()) - 45
        stale = output.read_text().replace(
            "kubio_collection_last_success_seconds " + str(row["stamp"]),
            "kubio_collection_last_success_seconds " + str(stamp),
        )
        temp = root / "stale"
        temp.write_text(stale)
        temp.replace(output)
        capture("stale", dict(row, stamp=stamp, age=int(time.time()) - stamp), LOST)
        temp.write_bytes(b"")
        temp.replace(output)
        capture("empty", {}, LOST)
        capture("fresh", collect(), turn="0")
    data["duration"] = round(time.monotonic() - start, 3)
    return data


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
    if not args.kubio or not args.output:
        p.error("--kubio and --output are required")
    spec = args.output.with_suffix(".plan.json")
    tools = paths(args.kubio)
    setup = plan(tools)
    if args.dry_run:
        with spec.open("x") as f:
            json.dump(setup, f, indent=2, sort_keys=True)
            f.write("\n")
        print(json.dumps(setup["estimated_s"]))
        return
    check(
        not args.output.exists() and setup == json.loads(spec.read_text()),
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
