"""Compare the actual M28 guard corpus, then exercise routing-specific failures."""

import argparse
import hashlib
import json
import os
import secrets
import stat
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import m28_guards as old
from m26_model import load, require, sha


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def added(marker):
    full = old.source()
    head, actions = full.split("    route {", 1)
    route = "route {" + actions.rsplit("}", 1)[0]
    protected = "handle /orders {\n" + route + "}\n"
    public = 'handle {\n respond "not found" 404\n}\n'

    def wrap(branches):
        return head + "route {\n" + branches + "}\n}\n"

    def before_origin(text):
        return full.replace(old.PROXY, text + "\n " + old.PROXY)

    return {
        "no-choice": old.variants(marker)["rewrite"],
        "two-rewrites": before_origin("rewrite * /one\n rewrite * /two"),
        "dynamic": before_origin("rewrite * /{path}"),
        "matcher": before_origin("rewrite /orders /other"),
        "uri-after": before_origin("uri strip_prefix /orders"),
        "invalid-query": before_origin("rewrite * /orders?v=%XZ&ticket=" + marker),
        "pre-remove": full.replace(
            old.TARGET, "request_header -Authorization\n " + old.TARGET
        ),
        "post-proxy": full.replace(old.PROXY, old.PROXY + "\n rewrite * /late"),
        "missing-fallback": wrap(protected),
        "unreachable": wrap(public + protected),
        "collision": wrap(protected + protected.replace("/orders", "/ORDERS") + public),
        "double-auth": full.replace(
            old.TARGET, old.TARGET + " {\n uri /first\n }\n " + old.TARGET
        ),
        "ambiguous": wrap(protected.replace("/orders", "/orders*") + public),
        "regexp": head
        + "@bad path_regexp ^/foo\nroute {\n"
        + protected.replace("/orders", "@bad")
        + public
        + "}\n}\n",
        "cel": head
        + "@bad expression true\nroute {\n"
        + protected.replace("/orders", "@bad")
        + public
        + "}\n}\n",
        "many": wrap(
            protected
            + "".join(f"handle /r{i} {{\n respond ok\n}}\n" for i in range(256))
            + public
        ),
        "deep": head + "route {\n" * 33 + route + "}\n" * 34,
        "size": full + "#" + " " * (1 << 20),
    }


def check(root, files):
    # Keep the previous runner's raw inputs and publication assertions for
    # all unchanged cases. Test the changed contract separately, never as a denial.
    variants = old.variants
    with patch.object(
        old,
        "variants",
        lambda secret: {k: v for k, v in variants(secret).items() if k != "rewrite"},
    ):
        result = old.exercise(
            root, {"X": files["X"], "cli": files["cli"], "old": files["M27"]}
        )
    private = secrets.token_hex(24)
    sensitive = [private.encode(), (root / "leaf.key").read_bytes().splitlines()[1]]
    src = root / "Caddyfile"

    def submit(label, text, rc=2, checker=files["X"]):
        src.write_text(text)
        target = root / f"fresh-{label}.toml"
        report = root / f"fresh-{label}.json"
        opts = old.MAPPING + old.SELECT + ([] if label == "no-choice" else old.SESSION)
        cmd = [
            files["cli"],
            "convert",
            src,
            *opts,
            "--kubio",
            checker,
            "--out",
            target,
            "--report",
            report,
            "--format",
            "json",
        ]
        p = subprocess.run(cmd, check=False, capture_output=True, timeout=8)
        require(p.returncode == rc and src.read_text() == text, label)
        require(
            not any(x in p.stdout + p.stderr + report.read_bytes() for x in sensitive),
            label + " secret",
        )
        require(
            report.read_bytes() == p.stdout
            and stat.S_IMODE(report.stat().st_mode) == 0o600,
            "report",
        )
        info = json.loads(p.stdout)
        old.VALIDATOR.validate(info)
        require(
            target.exists() == (rc == 0) and not list(root.glob(".kubio-migrate-*")),
            label + " publication",
        )
        if rc == 0:
            require(
                stat.S_IMODE(target.stat().st_mode) == 0o600
                and info["validation"] == "passed",
                label,
            )
            return target
        if label == "incompatible":
            require(info["validation_error"] == "check_rejected", label)
            return "check_rejected"
        rows = [
            {
                "code": i["code"],
                "line": i["location"]["line"],
                "column": i["location"]["column"],
            }
            for i in info["items"]
            if i["decision"] in ("invalid", "unsupported") and i["remedy"]
        ]
        require(rows and info["validation"] == "not_run", label)
        return rows

    texts = variants(private)
    result["source_hashes"] = {k: digest(texts[k]) for k in ("rewrite", "wrong-order")}
    raw = texts["rewrite"]
    result["previous_server"] = submit("incompatible", raw, checker=files["M28"])
    config = submit("exact", raw, 0)
    import tomllib

    route = tomllib.loads(config.read_text())["site"][0]["route"][0]
    require(
        route["rewrite"] == "/public"
        and not route.get("rewrite_before_auth")
        and route["forward_auth"]["strip_credentials"],
        "rewrite stage",
    )
    result["rewrite"] = {
        "sha256": sha(config),
        "validation": "passed",
        "stage": "after_approval",
    }
    result["added"] = {k: submit(k, v) for k, v in added(private).items()}
    return result


def audit(row):
    require(
        row["version"] == "kubio-migrate M29 (kubio.migrate.v1)"
        and row["default"] == ["session_input"],
        "selection",
    )
    require(row["compare"] == {"auth": "blocked", "probe": [[6, 7]]}, "probe preview")
    require(
        row["active"] == row["repeat"] == row["retry"]
        and row["protections"] == old.PROTECTIONS,
        "protections",
    )
    require(row["secret_hits"] == row["unsafe_publications"] == 0, "guard safety")
    require(row["old"] == row["previous_server"] == "check_rejected", "old")
    require(
        row["rewrite"]["stage"] == "after_approval"
        and row["rewrite"]["validation"] == "passed",
        "rewrite",
    )
    require(
        row["source_hashes"]
        == {k: digest(old.variants("")[k]) for k in ("rewrite", "wrong-order")},
        "source",
    )
    require(set(row["guards"]) == set(old.DENY) - {"rewrite"}, "prior ids")
    for key, items in row["guards"].items():
        require(
            any(
                i["code"] == old.DENY[key][2] and min(i["line"], i["column"]) > 0
                for i in items
            ),
            key,
        )
    require(
        added("").keys() == row["added"].keys() and all(row["added"].values()),
        "extra denials",
    )
    return {
        "prior": len(old.DENY),
        "still_blocked": len(row["guards"]),
        "accepted": ["rewrite"],
        "new_denials": len(row["added"]),
        "unsafe_publications": 0,
        "secret_hits": 0,
    }


def main():
    parser = argparse.ArgumentParser()
    for key in ("output", "cli", "kubio", "old", "audit"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    a = parser.parse_args()
    plan_file = (a.audit or a.output).with_suffix(".plan.json")
    if a.audit:
        row = load(a.audit)
        require(
            row["plan_sha256"] == sha(plan_file)
            and load(plan_file)["source"] == sha(Path(__file__)),
            "plan",
        )
        print(json.dumps(audit(row)))
        return
    files = {
        "cli": a.cli.resolve(),
        "X": a.kubio.resolve(),
        "M28": a.old.resolve(),
        "M27": (old.ROOT / "dist/m27/kubio").resolve(),
    }
    plan = {
        "source": sha(Path(__file__)),
        "sha256": {k: sha(v) for k, v in files.items()},
        "template": sha(old.TEMPLATE),
        "prior": sha(Path(old.__file__)),
        "additional_blocks": list(added("")),
        "allow": ["rewrite"],
        "prior_block": sorted(set(old.DENY) - {"rewrite"}),
        "estimate_s": 6,
        "cap_s": 30,
    }
    if a.dry_run:
        with plan_file.open("x") as f:
            json.dump(plan, f, indent=2)
        return
    require(load(plan_file) == plan and not a.output.exists(), "plan")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        row = check(Path(tmp), files)
    audit(row)
    row["plan_sha256"] = sha(plan_file)
    with a.output.open("x") as f:
        json.dump(row, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
