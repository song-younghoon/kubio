"""Exercise the actual owner journal and publication steps without sockets."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collect

RUN = "a" * 32


def page(old, end, risks, run=RUN):
    lost = max(0, end - 256)
    gap, missing = "initial", None
    if old:
        former, seq = collect.parse(old["cursor"])
        if former != run:
            gap = "restart"
        elif seq < lost:
            gap, missing = "overwritten", lost - seq
        else:
            gap, missing = "none", 0
    first = end + 1 - len(risks)
    return {
        "version": 1,
        "capacity": 256,
        "run_id": run,
        "latest": end,
        "oldest": lost + 1 if end else None,
        "overwritten": lost,
        "gap": gap,
        "missing": missing,
        "next_cursor": f"{run}:{end}",
        "has_more": False,
        "events": [
            {"seq": i, "run_id": run, "risk": r, "host": "private.test"}
            for i, r in enumerate(risks, first)
        ],
    }


class History(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.public = Path(d.name)
        self.owner = self.public / "private"
        self.owner.mkdir(mode=0o700)
        self.journal = self.owner / collect.STATE
        self.output = self.public / collect.OUTPUT
        self.args = (self.owner, self.public, "site.toml", "kubio")

    def current(self):
        return json.loads(self.journal.read_text())["current"]

    def ingest(self, end, risks, run=RUN, init=False):
        def mock(old, *args):
            reply = page(old, end, risks, run)
            code = 4 if reply["gap"] in collect.GAPS else 0
            return collect.consume(old, reply, code)

        with patch("collect.fetch", side_effect=mock):
            return collect.write(*self.args, init=init)

    def test_init_and_retry(self):
        with self.assertRaises(ValueError):
            self.ingest(0, [])
        self.assertTrue(self.ingest(1, ["critical"], init=True))
        self.assertEqual(self.current()["counts"]["critical"], 0)
        self.assertTrue(self.ingest(3, ["critical", "unavailable"]))
        self.assertTrue(self.ingest(3, []))
        self.assertEqual(
            self.current()["counts"],
            {"critical": 1, "unavailable": 1, "restart": 0, "overwritten": 0},
        )
        self.assertFalse(self.ingest(3, ["critical", "unavailable"]))
        self.assertIn("history_success 0", self.output.read_text())
        self.assertEqual(self.current()["counts"]["critical"], 1)
        with self.assertRaises(ValueError):
            self.ingest(3, [], init=True)

    def test_gap_and_restart(self):
        self.ingest(0, [], init=True)
        self.ingest(257, ["unavailable"] * 256)
        self.ingest(1, ["critical"], run="f" * 32)
        self.assertEqual(
            self.current()["counts"],
            {"critical": 1, "unavailable": 256, "restart": 1, "overwritten": 1},
        )

    def test_interruption_at_each_rename(self):
        self.ingest(0, [], init=True)
        rename = os.replace
        for point in (1, 2, 3):
            calls = 0

            def interrupt(src, dst, point=point):
                nonlocal calls
                calls += 1
                if calls == point:
                    raise OSError
                return rename(src, dst)

            prior = self.current()
            with patch("os.replace", side_effect=interrupt), self.assertRaises(OSError):
                self.ingest(point, ["critical"])
            self.assertEqual(prior, self.current())
            self.assertTrue(self.ingest(point, ["critical"] if point == 1 else []))
            self.assertEqual(self.current()["counts"]["critical"], point)
            self.assertIn(
                f'entries_total{{kind="critical"}} {point}', self.output.read_text()
            )
            self.assertGreater(self.current()["observed"]["critical"], 0)
            self.assertEqual(set(self.owner.iterdir()), {self.journal})

    def test_commit_retries_do_not_extend_alert(self):
        self.ingest(0, [], init=True)
        rename = os.replace

        def fail_commit(src, dst):
            if dst == self.journal and json.loads(src.read_bytes())["pending"] is None:
                raise OSError
            return rename(src, dst)

        with patch("os.replace", side_effect=fail_commit):
            for now in (100, 401, 702):
                with (
                    patch("time.time_ns", return_value=now * 10**9),
                    self.assertRaises(OSError),
                ):
                    self.ingest(1, ["critical"])
                self.assertEqual(self.current()["counts"]["critical"], 0)
                self.assertIn(
                    'entries_observed_seconds{kind="critical"} 100.000',
                    self.output.read_text(),
                )
        self.assertTrue(self.ingest(1, []))
        self.assertEqual(self.current()["observed"]["critical"], 100_000)
        self.assertEqual(self.current()["counts"]["critical"], 1)

    def test_unpublished_page_alerts_on_recovery(self):
        self.ingest(0, [], init=True)
        rename = os.replace

        def fail_publication(src, dst):
            if dst == self.output:
                raise OSError
            return rename(src, dst)

        with (
            patch("time.time_ns", return_value=100 * 10**9),
            patch("os.replace", side_effect=fail_publication),
            self.assertRaises(OSError),
        ):
            self.ingest(1, ["critical"])
        with patch("time.time_ns", return_value=401 * 10**9):
            self.assertTrue(self.ingest(1, []))
        self.assertEqual(self.current()["observed"]["critical"], 401_000)

    def test_malformed_page(self):
        self.ingest(0, [], init=True)
        old = self.current()
        for update in [
            {"latest": 1},
            {"events": []},
            {"run_id": RUN.upper()},
            {"next_cursor": f"{RUN}:4"},
            {"has_more": True},
            {"missing": 1},
            {"gap": "none"},
        ]:
            p = page(old, 258, ["normal"] * 256)
            p.update(update)
            with self.assertRaises(ValueError):
                collect.consume(old, p, 4)

    def test_permissions(self):
        self.public.chmod(0o2750)
        self.ingest(0, [], init=True)
        self.ingest(1, ["critical"])
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(self.journal.stat().st_mode), 0o600)
        for file in self.output, self.journal:
            self.assertNotIn("private.test", file.read_text())
        self.assertNotIn(RUN, self.output.read_text())
        self.owner.chmod(0o750)
        with self.assertRaises(ValueError):
            self.ingest(1, [])
        self.owner.chmod(0o700)
        self.output.unlink()
        self.output.symlink_to("missing")
        with self.assertRaises(ValueError):
            self.ingest(1, [])
        self.output.unlink()
        self.journal.unlink()
        self.journal.symlink_to("missing")
        with self.assertRaises(ValueError):
            self.ingest(1, [])


if __name__ == "__main__":
    unittest.main()
