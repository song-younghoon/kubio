"""Exercise M30 and M31 zipapps on identical session pools. Never start a server."""

import argparse
import json
import os
import secrets
import stat
import subprocess
import tempfile
import tomllib
from pathlib import Path

import m28_guards as base
import m29_guards as previous
import m30_guards as prior
import test_migrate_pools as unit
from m26_model import ROOT, load, require, sha

OLD = ROOT / "bench/results/m30/publication/publication.json"
SHARED = "unit-shared"
ALLOWED = {"passive", "both"}
STATUS_REASON = "passive_window_required"
BOTH = prior.BOTH


def fixtures(secret):
    # Use the same two overlapping address sets as the M30 unit test.
    pair = unit.body(
        unit.handle("/accepted"),
        unit.handle("/rejected", unit.PAIR, "fail_duration 1s"),
    )
    archived = prior.sources(secret)
    denied = {
        k: v for k, v in archived.items() if k not in prior.ACCEPT and k != "count"
    }
    return denied | {
        SHARED: unit.site(pair),
        "both": archived["count"].replace(
            "lb_policy first",
            "lb_policy first\n unhealthy_status 503 5xx 503\n max_fails 3\n unhealthy_latency 250ms\n fail_duration 2s",
        ),
    }


def observe(root, files):
    # Keep the existing symlink, existing-output, signal, retry and secret tests
    # and their original expectations. This also creates the local test leaf.
    record = {"history": previous.check(root, files), "cases": {}}
    src = root / "Caddyfile"
    secret = secrets.token_hex(22)
    sensitive = (secret.encode(), (root / "leaf.key").read_bytes().splitlines()[1])

    def call(binary, op, rc, *args):
        p = subprocess.run(
            [binary, op, src, *base.MAPPING, *args, "--format", "json"],
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            timeout=6,
        )
        require(not any(x in p.stdout + p.stderr for x in sensitive), "diagnostic")
        require(p.returncode == rc, (op, rc, p.returncode))
        doc = json.loads(p.stdout)
        validator = base.PREVIEW if op == "compare" else base.VALIDATOR
        require(validator.is_valid(doc), "schema")
        return doc

    def publish(name, rc, checker="X", flags=BOTH):
        target = root / f"p17-{name}.toml"
        log = target.with_suffix(".json")
        doc = call(
            files["cli"],
            "convert",
            rc,
            *flags,
            "--out",
            target,
            "--report",
            log,
            "--kubio",
            files[checker],
        )
        require(
            load(log) == doc
            and stat.S_IMODE(log.stat().st_mode) == 0o600
            and target.exists() == (rc == 0)
            and not list(root.glob(".kubio-migrate-*"))
            and not any(x in log.read_bytes() for x in sensitive),
            "publication",
        )
        if rc:
            if checker != "X":
                require(doc["validation_error"] == "check_rejected", name)
                return doc["validation_error"]
            return prior.denials(doc)
        require(
            doc["validation"] == "passed"
            and stat.S_IMODE(target.stat().st_mode) == 0o600
            and not any(x in target.read_bytes() for x in sensitive),
            name,
        )
        config = tomllib.loads(target.read_text())
        (route,) = config["site"][0]["route"]
        require(
            route["forward_auth"]["strip_credentials"] and route["preserve_host"],
            "boundary",
        )
        (trace,) = [i["branch"]["pool"] for i in doc["items"] if "branch" in i]
        require(trace["name"] == route["upstream"], "pool")
        return {
            "pool": config["upstream"][route["upstream"]],
            "trace": trace,
            "sha256": sha(target),
        }

    for key, text in fixtures(secret).items():
        src.write_text(text)
        row = record["cases"][key] = {"sha256": sha(src)}
        row["M30"] = prior.denials(call(files["M30_cli"], "inspect", 2, *BOTH))
        if key not in ALLOWED:
            row["M31"] = publish(key, 2)
        else:
            row["M31"] = publish(key, 0)
            row["repeat"] = publish(key + "-again", 0)
            row["old"] = publish(key + "-old", 2, "M30")
            row["without_session"] = publish(key + "-automatic", 2, flags=base.SELECT)
            if key == "both":
                row["without_count"] = publish(key + "-probe", 2, flags=base.SESSION)
                preview = call(
                    files["cli"],
                    "compare",
                    0,
                    *BOTH,
                    "--sequence",
                    "FFSSFSSS",
                    "--initial",
                    "up",
                )
                row["preview"] = {
                    k: preview[k] for k in ("intervals", "window", "pool")
                }
        require(src.read_text() == text, "unchanged input")
    return record


def audit(record):
    archived = load(OLD)
    hist = record["history"]
    require(hist["version"] == "kubio-migrate M31 (kubio.migrate.v1)", "version")
    for field in (
        "guards",
        "added",
        "default",
        "old",
        "previous_server",
        "protections",
        "compare",
        "source_hashes",
        "secret_hits",
        "unsafe_publications",
    ):
        require(hist[field] == archived["historical"][field], field)
    require(hist["active"] == hist["retry"] == hist["repeat"], "interrupt")
    rows = record["cases"]
    require(rows.keys() == fixtures("").keys() and len(rows) == 24, "case ids")
    for key, row in rows.items():
        old = row["M30"]
        new = row["M31"]
        if key not in (SHARED, "both"):
            require(old == archived["cases"][key]["M30"], key)
        else:
            require(any(i["code"] == "passive" for i in old), key)
        if key in (
            "passive",
            "retry",
            "retry-window",
            "capacity",
            "status",
            "both",
            SHARED,
        ):
            require(
                row["sha256"] == previous.digest(fixtures("")[key]), key + " source"
            )
        if key not in ALLOWED:
            if key in (SHARED, "status"):
                code = "shared_passive" if key == SHARED else STATUS_REASON
                require(
                    any(
                        i["code"] == code and min(i["line"], i["column"]) > 0
                        for i in new
                    ),
                    key,
                )
            else:
                require(old == new, key + " preserved")
            continue
        pool = new["pool"]
        trace = new["trace"]
        window = trace["window"]
        require(
            new == row["repeat"] and row["old"] == "check_rejected", key + " replay"
        )
        require(
            any(i["code"] == "session_input" for i in row["without_session"]),
            key + " session",
        )
        require(
            pool["targets"]
            == trace["targets"]
            == ["http://127.0.0.1:9101", "http://127.0.0.1:9102"]
            and pool["retries"] == 0
            and pool["passive_health"] is False,
            key,
        )
        if key == "passive":
            require(
                pool["balance"] == "random"
                and "health_path" not in pool
                and "unhealthy_latency_ms" not in pool
                and "unhealthy_status" not in pool,
                key,
            )
            expected = [5000, 1, "caddy_default", [], None]
        else:
            require(
                row["preview"]["intervals"] == [[6, 7]]
                and row["preview"]["pool"] == trace["name"]
                and row["preview"]["window"]
                == window | {"origins": pool["targets"], "auth": "session", "rank": 1}
                and pool["health_counting"] == "caddy_2_11_9"
                and any(
                    i["code"] == "probe_passes_semantics" for i in row["without_count"]
                ),
                key,
            )
            expected = [2000, 3, "explicit", ["503", "5xx", "503"], 250]
        fields = [
            "fail_duration_ms",
            "max_fails",
            "max_fails_source",
            "unhealthy_status",
            "unhealthy_latency_ms",
        ]
        require([window[k] for k in fields] == expected, key + " trace")
        require(
            all(
                pool.get(k, [] if k == "unhealthy_status" else None) == window[k]
                for k in fields
                if k != "max_fails_source"
            ),
            key + " values",
        )
    return {
        "M29_retained": [len(hist["guards"]), len(hist["added"])],
        "M30_denied": 22,
        "still_blocked": 21,
        "supported": ["passive"],
        "unit_shared": "blocked",
        "double_selection": 1,
        "regression": 0,
        "unsafe": 0,
        "secret_hits": 0,
    }


def main():
    parser = argparse.ArgumentParser()
    for key in ("kubio", "cli", "output", "audit"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    seal = (args.output or args.audit).with_suffix(".plan.json")
    expected = {
        "source": sha(Path(__file__)),
        "prior": sha(OLD),
        "allow": sorted(ALLOWED),
        "deny": sorted(set(fixtures("")) - ALLOWED),
        "contract": "Compare both zipapps on identical M30 denial fixtures. Keep 21 blocked and allow only duration. Block the shared unit input. Check both choices, 0600, interruption, symlink, unchanged input, old-checker refusal and secret filtering.",
    }
    if args.audit:
        plan = load(seal)
        data = load(args.audit)
        require(
            data["plan_sha256"] == sha(seal)
            and all(plan[k] == v for k, v in expected.items()),
            "plan",
        )
        print(json.dumps(audit(data)))
        return
    files = {
        "X": args.kubio,
        "cli": args.cli,
        "M30_cli": ROOT / "dist/m30/kubio-migrate",
        **{f"M{n}": ROOT / f"dist/m{n}/kubio" for n in (27, 28, 30)},
    }
    plan = expected | {"cap_s": 30, "sha256": {k: sha(v) for k, v in files.items()}}
    if args.dry_run:
        with seal.open("x") as f:
            json.dump(plan, f, indent=2)
        return
    require(load(seal) == plan and not args.output.exists(), "plan")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as d:
        data = observe(Path(d), files)
        data["plan_sha256"] = sha(seal)
        with args.output.open("x") as f:
            json.dump(data, f, indent=2)
        audit(data)


if __name__ == "__main__":
    main()
