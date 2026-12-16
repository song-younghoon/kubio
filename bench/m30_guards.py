"""Compare two installed publishers against identical inputs without starting servers."""

import argparse
import json
import os
import secrets
import shutil
import stat
import subprocess
import tempfile
import tomllib
from pathlib import Path

import m28_guards as base
import m29_guards as previous

# Import only the archived fixture constants and formatter used by the unit test.
import test_migrate_session as fixture
from m26_model import ROOT, load, require, sha
from m26_selection import PREVIEW

OLD = ROOT / "bench/results/m29/publication/publication.json"
BOTH = [*base.SESSION, *base.SELECT]
ACCEPT = {
    "two-upstreams": ("random", "caddy_default", 9102),
    "round-robin": ("round_robin", "explicit", 9102),
    "unit-9222": ("random", "caddy_default", 9222),
}
OPTIONS = {
    "identity": "header_up Remote-User ",
    "alias": "header_up X_Authenticated_User ",
    "credential": "header_up Cookie ",
    "down": "header_down X-Authenticated-User ",
    "retry": "lb_retries 1",
    "retry-window": "lb_try_duration 1s",
    "passive": "fail_duration 5s",
    "status": "unhealthy_status 5xx",
    "capacity": "unhealthy_request_count 3",
    "unknown": "lb_policy random_choose 2",
    "duplicate": "lb_policy first\n lb_policy random",
    "timeout-only": "health_timeout 100ms",
    "health-secret": "health_uri /ready\n health_headers {\n Authorization \n }",
    "redirect": "health_uri /ready\n health_follow_redirects",
    "trust": "transport http {\n tls_insecure_skip_verify\n }",
}


def sources(secret):
    raw = base.source()
    proxy = base.PROXY
    two = proxy + " 127.0.0.1:9102"

    def block(options):
        return raw.replace(proxy, two + " {\n " + options + "\n }")

    return {
        "two-upstreams": raw.replace(proxy, two),
        "round-robin": block("lb_policy round_robin\n health_uri /ready"),
        "unit-9222": fixture.site(
            fixture.ROUTE.replace(fixture.PROXY, fixture.PROXY + " 127.0.0.1:9222")
        ),
        "unit-auth": fixture.site(fixture.ROUTE.replace("9101", "9191")),
        "unit-identity": fixture.site(
            fixture.ROUTE.replace(
                fixture.PROXY,
                fixture.PROXY + " {\nheader_up Remote-User " + secret + "\n}",
            )
        ),
        "last-auth": raw.replace(proxy, two + " http://127.0.0.1:9191"),
        "host-case": raw.replace(proxy, two + " API.test:9102 api.TEST:9102"),
        "same": raw.replace(proxy, two + " http://127.0.0.1:9102"),
        "dynamic": raw.replace(proxy, two + " {host}:9103"),
        "over": raw.replace(
            proxy,
            "reverse_proxy " + " ".join(f"127.0.0.1:{i}" for i in range(10000, 10257)),
        ),
        "count": block(
            "lb_policy first\n health_uri /ready\n health_fails 2\n health_passes 3"
        ),
        **{
            k: block(
                v.replace("Authorization \n", "Authorization " + secret + "\n")
                + (secret if v.endswith(" ") else "")
            )
            for k, v in OPTIONS.items()
        },
    }


def observe(root, files):
    before = previous.check(root, files)
    # The standalone 9222 unit fixture is gate.test. Keep the original
    # input byte-for-byte and issue a matching ephemeral leaf locally.
    shutil.copyfile(root / "leaf.key", root / "c.key")
    (root / "gate.ext").write_text(
        "subjectAltName=DNS:gate.test\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            "leaf.csr",
            "-CA",
            "ca.pem",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-days",
            "1",
            "-extfile",
            "gate.ext",
            "-out",
            "c.pem",
        ],
        cwd=root,
        timeout=5,
        check=True,
        capture_output=True,
    )
    secret = secrets.token_hex(22)
    markers = (secret.encode(), (root / "leaf.key").read_bytes().splitlines()[1])
    src = root / "Caddyfile"

    def run(cli, op, rc, *args):
        p = subprocess.run(
            [cli, op, src, *base.MAPPING, *args, "--format", "json"],
            check=False,
            capture_output=True,
            timeout=6,
        )
        require(not any(x in p.stdout + p.stderr for x in markers), "secret")
        require(p.returncode == rc, (op, rc, p.returncode))
        info = json.loads(p.stdout)
        (PREVIEW if op == "compare" else base.VALIDATOR).validate(info)
        return info

    def submit(name, rc, opts=BOTH, checker=files["X"]):
        out = root / f"{name}-pool.toml"
        report = out.with_suffix(".json")
        info = run(
            files["cli"],
            "convert",
            rc,
            *opts,
            "--kubio",
            checker,
            "--out",
            out,
            "--report",
            report,
        )
        require(
            load(report) == info and stat.S_IMODE(report.stat().st_mode) == 0o600,
            "report",
        )
        require(
            out.exists() == (rc == 0) and not list(root.glob(".kubio-migrate-*")), name
        )
        if rc == 0:
            require(
                stat.S_IMODE(out.stat().st_mode) == 0o600
                and info["validation"] == "passed",
                "mode",
            )
            config = tomllib.loads(out.read_text())
            route = config["site"][0]["route"][0]
            (pool,) = config["upstream"].values()
            require(
                route["preserve_host"]
                and route["forward_auth"]["strip_credentials"]
                and config["upstream"][route["upstream"]] == pool,
                "boundary",
            )
            return {"sha256": sha(out), "pool": pool, "name": route["upstream"]}
        if checker != files["X"]:
            require(info["validation_error"] == "check_rejected", "old checker")
            return info["validation_error"]
        return denials(info)

    records = {}
    for key, body in sources(secret).items():
        src.write_text(body)
        entry = records[key] = {"sha256": sha(src)}
        if key in ACCEPT or key.startswith("unit-"):
            entry["M29"] = denials(run(files["M29_cli"], "inspect", 2, *base.SESSION))
        if key in ACCEPT:
            info = run(files["cli"], "inspect", 0, *base.SESSION)
            (entry["trace"],) = [
                i["branch"]["pool"] for i in info["items"] if "branch" in i
            ]
            entry["M30"] = submit(key, 0, base.SESSION)
            entry["repeat"] = submit(key + "-repeat", 0)
            entry["incompatible"] = submit(key + "-old", 2, checker=files["M29"])
        elif key == "count":
            entry["blocked"] = submit(key + "-without-count", 2, base.SESSION)
            entry["without-session"] = submit(key + "-without-session", 2, base.SELECT)
            entry["compare"] = run(
                files["cli"],
                "compare",
                0,
                *BOTH,
                "--sequence",
                "FFSSFSSS",
                "--initial",
                "up",
            )["intervals"]
            entry["M30"] = submit(key, 0)
        else:
            entry["M30"] = submit(key, 2)
        require(src.read_text() == body, "input changed")
    return {"historical": before, "cases": records}


def denials(info):
    rows = [
        {k: i["location"][k] for k in ("line", "column")} | {"code": i["code"]}
        for i in info["items"]
        if i["decision"] in ("invalid", "unsupported") and i["remedy"]
    ]
    require(
        rows
        and info["selection"]["mode"] == "blocked"
        and info["validation"] == "not_run",
        "denial",
    )
    return rows


def audit(row):
    historical = row["historical"]
    require(historical["version"] == "kubio-migrate M30 (kubio.migrate.v1)", "version")
    prior = load(OLD)
    for k in ["guards", "added"]:
        require(historical[k].keys() == prior[k].keys(), k)
        for name, rows in historical[k].items():
            require(rows and all(min(r["line"], r["column"]) > 0 for r in rows), name)
            if k == "guards":
                require(any(r["code"] == base.DENY[name][2] for r in rows), name)
    for key in (
        "default",
        "old",
        "previous_server",
        "source_hashes",
        "protections",
        "compare",
        "secret_hits",
        "unsafe_publications",
    ):
        require(historical[key] == prior[key], key)
    require(
        historical["retry"] == historical["active"] == historical["repeat"],
        "interruption recovery",
    )
    records = row["cases"]
    require(records.keys() == sources("").keys(), "case IDs")
    for key, entry in records.items():
        if key in ACCEPT or key.startswith("unit-"):
            require(any(r["code"] == "session_proxy" for r in entry["M29"]), key)
        if key in ACCEPT:
            require(entry["sha256"] == previous.digest(sources("")[key]), key)
            now = entry["M30"]
            pool = now["pool"]
            policy, source, port = ACCEPT[key]
            trace = entry["trace"]
            require(
                entry["incompatible"] == "check_rejected" and now == entry["repeat"],
                key,
            )
            require(
                pool["targets"]
                == trace["targets"]
                == ["http://127.0.0.1:9101", f"http://127.0.0.1:{port}"]
                and now["name"] == trace["name"],
                key,
            )
            require(
                pool["balance"] == trace["balance"] == policy
                and trace["balance_source"] == source
                and not pool["passive_health"]
                and pool["retries"] == 0,
                key,
            )
            if key == "round-robin":
                require(
                    pool["health_path"] == "/ready"
                    and pool["health_timeout_ms"] == 5000
                    and pool["health_interval_ms"] == 30000,
                    key,
                )
            else:
                require("health_path" not in pool, key)
        elif key == "count":
            require(
                entry["compare"] == [[6, 7]]
                and entry["M30"]["pool"]["health_counting"] == "caddy_2_11_9"
                and entry["blocked"]
                and entry["without-session"],
                key,
            )
        else:
            require(
                isinstance(entry["M30"], list)
                and all(min(r["line"], r["column"]) > 0 for r in entry["M30"]),
                key,
            )
    return {
        "M29_retained": [len(historical[k]) for k in ("guards", "added")],
        "M29_to_M30": list(ACCEPT),
        "double_selection": 1,
        "denied": len(records) - len(ACCEPT) - 1,
        "unsafe": 0,
        "secret_hits": 0,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for k in ("kubio", "cli", "output", "audit"):
        parser.add_argument("--" + k, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    a = parser.parse_args()
    plan_file = (a.audit or a.output).with_suffix(".plan.json")
    if a.audit:
        doc = load(a.audit)
        require(
            doc["plan_sha256"] == sha(plan_file)
            and load(plan_file)["source"] == sha(Path(__file__)),
            "plan",
        )
        print(json.dumps(audit(doc)))
    else:
        files = {
            "X": a.kubio,
            "cli": a.cli,
            "M29_cli": ROOT / "dist/m29/kubio-migrate",
            **{f"M{n}": ROOT / f"dist/m{n}/kubio" for n in (27, 28, 29)},
        }
        plan = {
            "cap_s": 30,
            "sha256": {k: sha(v) for k, v in files.items()},
            "source": sha(Path(__file__)),
            "allow": list(ACCEPT),
            "both_choices": "count",
            "deny": sorted(set(sources("")) - set(ACCEPT) - {"count"}),
            "prior": sha(OLD),
        }
        if a.dry_run:
            with plan_file.open("x") as f:
                json.dump(plan, f, indent=2)
        else:
            require(load(plan_file) == plan and not a.output.exists(), "plan")
            os.umask(0o077)
            with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
                doc = observe(Path(tmp), files)
                doc["plan_sha256"] = sha(plan_file)
                with a.output.open("x") as f:
                    json.dump(doc, f, indent=2)
                audit(doc)
