"""Offline CLI publication tests. A local checker double exercises failure paths."""

import json
import os
import resource
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
CLI = SCRIPTS / "kubio-migrate"
CADDY = """{
    admin off
    auto_https off
    persist_config off
}

http://example.test:8123 {
    bind 127.0.0.1
    respond "hello" 200
}
"""


def no_writes():
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))


class MigrationIO(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "Caddyfile"
        self.source.write_text(CADDY)
        self.result = self.root / "install"
        self.result.mkdir()
        self.toml = self.result / "kubio.toml"
        self.report = self.result / "report.json"
        self.checker = self.root / "check-only"
        self.secret = secrets.token_hex(24)
        self.program("")

    def program(self, action):
        self.checker.write_text(f"""#!{sys.executable}
import sys, time
from pathlib import Path
assert sys.argv[1:3] == ["check", "-c"]
p = Path(sys.argv[3])
assert p.parent.resolve() == Path("install").resolve()
assert (p.stat().st_mode & 0o777) == 0o600
assert "example.test" in p.read_text()
print("{self.secret}", file=sys.stderr)
{action}
print(p, "OK")
""")
        self.checker.chmod(0o700)

    def command(self, *, source=None, target=None, report=None, checker=None):
        return [
            CLI,
            "convert",
            source or self.source,
            "--out",
            target or self.toml,
            "--report",
            report or self.report,
            "--kubio",
            checker or self.checker,
            "--format",
            "json",
        ]

    def call(self, code, *args, **kwargs):
        result = subprocess.run(
            args, cwd=self.root, capture_output=True, timeout=5, check=False, **kwargs
        )
        self.assertFalse(self.secret.encode() in result.stdout + result.stderr)
        self.assertEqual(result.returncode, code)
        self.assertEqual(list(self.root.rglob(".kubio-migrate-*")), [])
        if self.report.is_file():
            self.assertFalse(self.secret.encode() in self.report.read_bytes())
        return result

    def test_inspect_is_read_only(self):
        before = list(self.root.rglob("*"))
        run = self.call(0, CLI, "inspect", self.source, "--format", "json")
        self.assertEqual(json.loads(run.stdout)["validation"], "not_run")
        self.assertEqual(before, list(self.root.rglob("*")))

    def test_output_mode_even_with_permissive_umask(self):
        run = self.call(0, *self.command(), umask=0)
        self.assertEqual(run.stderr, b"")
        self.assertEqual(self.report.read_bytes(), run.stdout)
        self.assertEqual(json.loads(run.stdout)["validation"], "passed")
        for dest in (self.report, self.toml):
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)

    def test_existing_paths_and_aliases(self):
        alias = self.root / "alias"
        alias.hardlink_to(self.source)
        for options in (
            {"target": self.source},
            {"report": self.source},
            {"target": alias},
            {"target": self.result},
            {"report": self.toml},
            {"report": self.result / ".." / "install" / "kubio.toml"},
        ):
            with self.subTest(options=options):
                self.call(1, *self.command(**options))
                self.assertEqual(alias.read_text(), CADDY)
                self.assertEqual(list(self.result.iterdir()), [])

    def test_cannot_replace_outputs(self):
        for existing, missing in ((self.toml, self.report), (self.report, self.toml)):
            existing.write_text("original")
            self.call(1, *self.command())
            self.assertEqual(existing.read_text(), "original")
            self.assertFalse(missing.exists())
            existing.unlink()

    def test_reject_input_fifo_and_symlinks(self):
        linked = self.root / "linked"
        linked.symlink_to(self.result)
        named = self.root / "named"
        named.symlink_to(self.source)
        dangling = self.root / "dangling"
        dangling.symlink_to(self.root / "nonexistent")
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        for options in (
            {"source": fifo},
            {"source": named},
            {"source": linked / ".." / self.source.name},
            {"target": linked / "output"},
            {"target": linked / ".." / "install" / "output"},
            {"report": linked / "report"},
            {"report": linked / ".." / "install" / "report"},
            {"target": named},
            {"report": dangling},
        ):
            with self.subTest(options=options):
                self.call(1, *self.command(**options))
                self.assertEqual(list(self.result.iterdir()), [])
                self.assertTrue(dangling.is_symlink())
                self.assertEqual(self.source.read_text(), CADDY)

    def test_checker_rejection_is_redacted(self):
        self.program(f'print("{self.secret}"); sys.exit(1)')
        result = self.call(2, *self.command())
        self.assertEqual(
            json.loads(result.stdout)["validation_error"], "check_rejected"
        )
        self.assertEqual(result.stdout, self.report.read_bytes())
        self.assertFalse(self.toml.exists())

    def test_cannot_execute_the_source(self):
        marker = self.root / "executed"
        interpreter = self.root / "probe"
        interpreter.write_text("#!/bin/sh\ntouch executed\n")
        interpreter.chmod(0o700)
        self.source.write_text(f"#!{interpreter}\n" + CADDY)
        self.source.chmod(0o700)
        checker = self.root / "alias"
        checker.hardlink_to(self.source)
        self.call(1, *self.command(checker=checker))
        self.assertFalse(marker.exists())
        self.assertEqual(list(self.result.iterdir()), [])

    def test_missing_or_wrong_executable(self):
        for checker in (self.root / "missing", "/bin/true"):
            self.call(1, *self.command(checker=checker))
            self.assertEqual(list(self.result.iterdir()), [])

    def test_input_errors_and_usage(self):
        self.call(64, CLI, "inspect", self.source, "--unknown", self.secret)
        for value in (b"ok\n\xff", b"." * (2**20 + 1)):
            self.source.write_bytes(value)
            result = self.call(2, *self.command())
            self.assertEqual(json.loads(result.stdout)["status"], "invalid")
            self.assertFalse(self.toml.exists())
            self.report.unlink()

    def test_writing_failed(self):
        self.call(1, *self.command(), preexec_fn=no_writes)
        self.assertEqual(list(self.result.iterdir()), [])

    def test_unexpected_candidate_change(self):
        self.program('p.write_text("replacement")')
        self.call(1, *self.command())
        self.assertEqual(list(self.result.iterdir()), [])

    def test_collision_after_validation(self):
        for dest in (self.toml, self.report):
            self.program(f'(p.parent / "{dest.name}").write_text("other")')
            self.call(1, *self.command())
            self.assertEqual(list(self.result.iterdir()), [dest])
            self.assertEqual(dest.read_text(), "other")
            dest.unlink()

    def test_directory_replaced_during_check(self):
        self.program(
            'Path("install").rename("moved")\nPath("install").symlink_to("moved")'
        )
        self.call(1, *self.command())
        self.assertEqual(list((self.root / "moved").iterdir()), [])

    def test_termination_cleans_staging_files(self):
        self.program('Path("checking").touch()\ntime.sleep(10)')
        with subprocess.Popen(
            self.command(),
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as child:
            try:
                deadline = time.monotonic() + 3
                while not (self.root / "checking").exists():
                    self.assertIsNone(child.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                child.terminate()
                out, err = child.communicate(timeout=3)
                self.assertFalse(self.secret.encode() in out + err)
                self.assertEqual(child.returncode, 1)
            finally:
                if child.poll() is None:
                    child.kill()
        self.assertEqual(list(self.result.iterdir()), [])

    def test_blocked_input_needs_no_checker(self):
        self.source.write_text(CADDY.replace("respond", "unknown_plugin"))
        run = self.call(2, *self.command(checker=self.root / "missing"))
        self.assertEqual(self.report.read_bytes(), run.stdout)
        self.assertEqual(json.loads(run.stdout)["validation"], "not_run")
        self.assertFalse(self.toml.exists())

    def test_older_checker_cannot_trigger_option_removal(self):
        self.source.write_text(
            CADDY.replace(
                'respond "hello" 200',
                "reverse_proxy 127.0.0.1:8124 {\n health_uri /ready\n health_timeout 500ms\n}",
            )
        )
        self.program("""with Path("calls").open("a") as log:
    print("health_timeout_ms = 500" in p.read_text(), file=log)
if "health_timeout_ms" in p.read_text():
    sys.exit(1)""")
        run = self.call(2, *self.command())
        self.assertEqual((self.root / "calls").read_text(), "True\n")
        self.assertEqual(self.report.read_bytes(), run.stdout)
        row = json.loads(run.stdout)
        self.assertEqual(row["validation_error"], "check_rejected")
        self.assertEqual(row["validation"], "failed")
        self.assertFalse(self.toml.exists())

    def test_selected_counting_requires_matching_checker(self):
        self.source.write_text(
            CADDY.replace(
                'respond "hello" 200',
                "reverse_proxy 127.0.0.1:8124 {\n health_uri /ready\n"
                " health_passes 3\n health_fails 2\n health_headers {\n X-Probe "
                + self.secret
                + "\n }\n}",
            )
        )
        self.program("""import tomllib
pool=tomllib.loads(p.read_text())["upstream"]["pool_1"]
with Path("calls").open("a") as log:
    print(pool["health_counting"],pool["health_passes"],pool["health_fails"],file=log)
sys.exit(1)""")
        option = ["--probe-counting", "caddy-2.11.9"]
        for extra in (option * 2, ["--probe-counting", self.secret]):
            self.call(64, *self.command(), *extra)
        self.call(2, CLI, "inspect", self.source)
        self.call(0, CLI, "inspect", self.source, *option)
        self.call(
            0, CLI, "compare", self.source, "--initial", "up", "--sequence", "FSFS"
        )
        self.call(1, *self.command(), *option, preexec_fn=no_writes)
        self.assertEqual(list(self.result.iterdir()), [])
        run = self.call(2, *self.command(), *option)
        self.assertEqual((self.root / "calls").read_text(), "caddy_2_11_9 3 2\n")
        row = json.loads(run.stdout)
        self.assertEqual(row["selection"]["mode"], "blocked")
        self.assertEqual(row["validation_error"], "check_rejected")
        self.assertFalse(self.toml.exists())
        self.assertEqual(run.stdout, self.report.read_bytes())
        self.call(1, *self.command(), *option)
        self.report.unlink()
        self.toml.symlink_to(self.source)
        self.call(1, *self.command(), *option)
        self.assertTrue(self.toml.is_symlink())
        self.toml.unlink()
        self.program("")
        self.call(0, *self.command(), *option, umask=0)
        self.assertIn(self.secret, self.toml.read_text())
        for dest in (self.toml, self.report):
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        self.assertEqual(
            json.loads(self.report.read_bytes())["selection"]["mode"], "policy"
        )

    def test_probe_values_only_in_protected_toml(self):
        self.source.write_text(
            CADDY.replace(
                'respond "hello" 200',
                "reverse_proxy 127.0.0.1:8124 {\n health_uri /ready\n"
                " health_headers {\n X-Probe " + self.secret + "\n }\n}",
            )
        )
        self.call(0, CLI, "inspect", self.source)
        self.call(0, CLI, "inspect", self.source, "--format", "json")
        self.call(0, *self.command(), umask=0)
        self.assertTrue(self.secret in self.toml.read_text())
        for output in (self.toml, self.report):
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)

    def test_blocked_probe_is_never_published_or_disclosed(self):
        self.source.write_text(
            CADDY.replace(
                'respond "hello" 200',
                "reverse_proxy 127.0.0.1:8124 {\n health_uri /ready\n"
                " health_headers {\n Authorization " + self.secret + "\n }\n}",
            )
        )
        self.call(2, CLI, "inspect", self.source)
        self.call(2, *self.command(checker=self.root / "missing"))
        self.assertFalse(self.toml.exists())
        self.assertIn("probe_header_name", self.report.read_text())

    def test_convert_without_report(self):
        run = self.call(
            0, CLI, "convert", self.source, "--out", self.toml, "--kubio", self.checker
        )
        self.assertIn(b"passed", run.stdout)
        self.assertEqual(list(self.result.iterdir()), [self.toml])

    def test_block_staging_under_static_root(self):
        self.source.write_text(
            CADDY.replace('respond "hello" 200', "root * ./install\n    file_server")
        )
        self.report = self.root / "outside.json"
        run = self.call(2, *self.command())
        self.assertEqual(json.loads(run.stdout)["validation_error"], "local_reference")
        self.assertEqual(list(self.result.iterdir()), [])

    def test_input_in_served_directory(self):
        content = self.root / "public"
        content.mkdir()
        self.source = content / "Caddyfile"
        self.source.write_text(
            CADDY.replace('respond "hello" 200', "root * .\n    file_server")
        )
        run = self.call(2, *self.command())
        self.assertEqual(json.loads(run.stdout)["validation_error"], "local_reference")
        self.assertFalse(self.toml.exists())

    def test_reject_symlink_ancestor_of_static_root(self):
        (self.root / "content" / "public").mkdir(parents=True)
        (self.root / "alias").symlink_to("content")
        self.source.write_text(
            CADDY.replace(
                'respond "hello" 200', "root * ./alias/public\n    file_server"
            )
        )
        run = self.call(2, *self.command())
        self.assertEqual(json.loads(run.stdout)["validation_error"], "local_reference")
        self.assertFalse(self.toml.exists())

    def test_root_cannot_traverse_parent(self):
        self.source.write_text(
            CADDY.replace('respond "hello" 200', "root * ../public\n    file_server")
        )
        run = self.call(2, *self.command(checker=self.root / "missing"))
        self.assertEqual(json.loads(run.stdout)["validation"], "not_run")
        self.assertFalse(self.toml.exists())

    def test_reproducible_standalone_tool(self):
        first, second = self.root / "one", self.root / "two"
        for path in (first, second):
            self.call(0, sys.executable, SCRIPTS / "build_migrate.py", "--out", path)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertTrue(os.access(first, os.X_OK))
        self.assertIn(b"kubio-migrate M30", self.call(0, first, "--version").stdout)
        args = ("inspect", self.source, "--format", "json")
        expected = self.call(0, CLI, *args).stdout
        self.assertEqual(self.call(0, first, *args).stdout, expected)


if __name__ == "__main__":
    unittest.main()
