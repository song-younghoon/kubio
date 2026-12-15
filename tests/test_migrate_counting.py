"""Offline M26 coverage of policy selection, preview, diagnostics and publication."""

import itertools
import json
import secrets
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from migrate.core import analyze
from migrate.counting import compare, render_preview
from migrate.report import render_text

INPUT = ROOT / "examples/m25/Caddyfile.blocked"
CHOICE = "caddy-2.11.9"
POLICY = "caddy_2_11_9"


def schema(name):
    spec = json.loads((ROOT / "scripts/migrate" / name).read_text())
    jsonschema.Draft202012Validator.check_schema(spec)
    return jsonschema.Draft202012Validator(spec)


REPORT = schema("schema.json")
PREVIEW = schema("compare.schema.json")


def site(*directives):
    return (
        "http://policy.test:18080 {\n bind 127.0.0.1\n"
        + "\n".join(directives)
        + "\n}\n"
    )


def active(options, path="", port=9250):
    return f"reverse_proxy {path} 127.0.0.1:{port} {{\nhealth_uri /ready\n{options}\n}}"


def oracle(sequence, passes, fails, initial, *, cumulative):
    # Compute from slices of the input since the last transition. No running counter.
    up = initial == "up"
    changed = 0
    for end in range(1, len(sequence) + 1):
        window = sequence[changed:end]
        expected, threshold = ("F", fails) if up else ("S", passes)
        count = (
            window.count(expected)
            if cumulative
            else len(window) - len(window.rstrip(expected))
        )
        if count == threshold:
            changed = end
            up = not up
            count = 0
        yield {"up": up, "progress": count}


class Counting(unittest.TestCase):
    def analyze(self, source, mode, *, opt=CHOICE, **maps):
        report, text = analyze(source, INPUT, maps, probe_counting=opt)
        REPORT.validate(report)
        self.assertEqual(mode, report["selection"]["mode"])
        self.assertEqual(mode == "blocked", text is None)
        return report, tomllib.loads(text) if text else None

    def test_unmodified_input(self):
        source = INPUT.read_text()
        default, _ = self.analyze(source, "blocked", opt=None)
        self.assertEqual(
            [
                (i["location"]["line"], i["code"])
                for i in default["items"]
                if i["decision"] == "unsupported"
            ],
            [(11, "probe_passes_semantics"), (12, "probe_fails_semantics")],
        )
        self.assertIn("--probe-counting caddy-2.11.9", render_text(default))
        selected, toml = self.analyze(source, "policy")
        self.assertEqual(selected["probe_pools"], default["probe_pools"])
        self.assertEqual(selected["selection"]["pools"], ["pool_1"])
        self.assertEqual(len(selected["selection"]["limits"]), 4)
        self.assertIn("health_counting=caddy_2_11_9", render_text(selected))
        pool = toml["upstream"]["pool_1"]
        self.assertEqual(
            {k: v for k, v in pool.items() if k.startswith("health_")},
            {
                "health_counting": POLICY,
                "health_fails": 2,
                "health_passes": 3,
                "health_method": "HEAD",
                "health_status": "204",
                "health_path": "/ready",
                "health_headers": {"X-Probe": "kubio", "X-Region": "local"},
                "health_interval_ms": 250,
                "health_timeout_ms": 800,
            },
        )
        (policy,) = [
            s
            for i in selected["items"]
            for s in i.get("settings", [])
            if s["source"] == "policy"
        ]
        self.assertEqual(
            policy,
            {
                "target": "upstream.pool_1.health_counting",
                "value": POLICY,
                "source": "policy",
            },
        )
        result = compare(default, "pool_1", "up", "FFSSFSSS")
        PREVIEW.validate(result)
        self.assertEqual(5, result["first_progress_difference"])
        self.assertEqual(6, result["first_difference"])
        self.assertEqual([[6, 7]], result["intervals"])
        self.assertIn("6~7", render_preview(result))
        self.assertIn("다른 정상 원점", result["routing"])

    def test_scope(self):
        source = site(
            active("health_passes 65535", "/a"),
            active("health_passes 1\nhealth_fails 1", "/b", 9251),
            active("health_fails 2", "/c", 9252),
            active("", "/d", 9253),
            "reverse_proxy 127.0.0.1:9254",
        )
        default, _ = self.analyze(source, "blocked", opt=None)
        selected, toml = self.analyze(source, "policy")
        pools = toml["upstream"]
        self.assertEqual(len(pools), 4)
        self.assertEqual(pools["pool_1"]["health_passes"], 65535)
        self.assertEqual(pools["pool_3"]["health_fails"], 2)
        self.assertEqual(selected["selection"]["pools"], ["pool_1", "pool_3"])
        self.assertEqual(
            [p.get("health_counting") for p in pools.values()],
            [POLICY, None, POLICY, None],
        )
        for name in (None, "pool_5"):
            result = compare(default, name, "down", "SFS")
            PREVIEW.validate(result)
            self.assertEqual("blocked", result["status"])
        result = compare(default, "pool_1", "down", "SFS")
        self.assertEqual(2, result["steps"][-1]["X"]["progress"])
        self.assertEqual(1, result["steps"][-1]["K"]["progress"])
        self.assertIn("단일 원점", result["routing"])
        self.assertIsNone(result["first_difference"])
        for name in ("pool_2", "pool_4"):
            result = compare(default, name, "up", "FSFS")
            self.assertEqual([], result["intervals"])
            self.assertIsNone(result["first_progress_difference"])

    def test_one_mode_per_file(self):
        for proxy in (
            active("health_passes 1"),
            active(""),
            "reverse_proxy 127.0.0.1:9254",
        ):
            report, out = self.analyze(site(proxy), "automatic")
            _, prior = self.analyze(site(proxy), "automatic", opt=None)
            self.assertEqual(report["selection"]["pools"], [])
            self.assertEqual(prior, out)
        for opts, mode in [("", "mapping"), ("health_fails 2", "policy")]:
            report, _ = self.analyze(
                site(active(opts, "/a"), "file_server"), mode, root="/srv/example"
            )
            self.assertEqual(["root"], report["selection"]["mappings"])

    def test_opt_in_does_not_relax_other_requirements(self):
        secret = secrets.token_hex(12)
        for directive in (
            active("health_passes 2", port=80),
            active("health_passes 2").replace("health_uri /ready", ""),
            active("health_passes 2\nhealth_passes 3"),
            active("health_passes 2\nhealth_fails 1.0"),
            active("health_passes 65536"),
            active("health_passes 2\nhealth_method POST"),
            active(
                "health_passes 2\nhealth_headers {\n Authorization " + secret + "\n}"
            ),
            active("health_passes 2\nhealth_follow_redirects"),
            active("health_passes 2\nunsupported " + secret),
        ):
            report, _ = self.analyze(site(directive), "blocked")
            self.assertNotIn(secret, render_text(report) + json.dumps(report))
            self.assertFalse(report["probe_pools"])
            self.assertEqual(compare(report, None, "up", "F")["status"], "blocked")

    def test_all_short_sequences(self):
        for passes, fails in itertools.product(range(1, 5), repeat=2):
            source = site(active(f"health_fails {fails}\nhealth_passes {passes}"))
            report, _ = self.analyze(
                source, "automatic" if passes == fails == 1 else "blocked", opt=None
            )
            for initial in ("up", "down"):
                for bits in itertools.product("FS", repeat=8):
                    script = "".join(bits)
                    preview = compare(report, None, initial, script)
                    up = {}
                    for key in ("K", "X"):
                        rows = list(
                            oracle(
                                script, passes, fails, initial, cumulative=key == "X"
                            )
                        )
                        self.assertEqual([row[key] for row in preview["steps"]], rows)
                        up[key] = [row["up"] for row in rows]
                    indices = [i + 1 for i in range(8) if up["K"][i] != up["X"][i]]
                    self.assertEqual(
                        indices[0] if indices else None, preview["first_difference"]
                    )
                    self.assertEqual(
                        indices,
                        [i for a, b in preview["intervals"] for i in range(a, b + 1)],
                    )

    def test_packaged_preview_rejects_ambiguous_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "migrate"
            subprocess.run(
                [sys.executable, ROOT / "scripts/build_migrate.py", "--out", tool],
                check=True,
            )
            secret = secrets.token_hex(14)
            cmd = [tool, "compare", INPUT, "--initial", "up", "--sequence"]
            for expected, args in [
                (0, ["SF" * 512]),
                (2, ["FS", "--pool", secret]),
                (64, ["FS", "--pool", "pool_1", "--pool", "pool_1"]),
                (64, ["FS", "--initial", "down"]),
                (64, ["FS", "--sequence", "SS"]),
                (64, ["F" * 1025]),
                (64, [""]),
                (64, ["S F"]),
                (64, ["sf"]),
                (64, [secret]),
                (64, ["FS", "--out", Path(tmp) / "result"]),
            ]:
                result = subprocess.run(
                    [*cmd, *args, "--format", "json"],
                    cwd=tmp,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(result.returncode, expected)
                self.assertNotIn(secret.encode(), result.stdout + result.stderr)
                if expected == 64:
                    self.assertFalse(result.stdout)
                else:
                    PREVIEW.validate(json.loads(result.stdout))
            self.assertEqual(list(Path(tmp).iterdir()), [tool])
