"""Deterministic access, type and publication checks. No listeners or CA calls."""

import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collect

PREFIX = b"""kubio_live 1
kubio_ready 1
kubio_draining 0
kubio_certificate_event_drops_total 0
kubio_certificate_transitions_total{risk="critical"} 0
kubio_certificate_recoveries_total 0
kubio_certificate_observer_lag_seconds 0.0295
"""
RISK = b'kubio_certificate_risk{site="2",source="acme"} 2\n'
ID = b'kubio_certificate_identity{site="2",source="acme"} 87654321\n'
END = b"kubio_certificate_snapshot_complete 1\n"
FULL = PREFIX + RISK + ID + END


class Collection(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.dest = self.root / "kubio.prom"
        self.args = (self.root, self.root / "input", "kubio")

    def publish(self, raw):
        with patch("subprocess.check_output", return_value=raw):
            return collect.write(*self.args)

    def test_fails_closed(self):
        self.assertTrue(self.publish(FULL))
        previous = collect.previous(self.dest)
        for raw in [
            b"",
            b"\n",
            b"not ready\n",
            PREFIX.split(b"kubio_certificate")[0],
            FULL.replace(b"ready 1", b"ready 0"),
            FULL.replace(b"draining 0", b"draining 1"),
            FULL[:-1],
            PREFIX + RISK + ID,
            FULL.replace(END, ID + END),
            FULL.replace(END, RISK + END),
            PREFIX + ID + END,
            PREFIX + RISK + END,
            FULL.replace(b"2\n", b"9\n"),
            FULL.replace(b'site="2"', b'site="sensitive"'),
        ]:
            with self.subTest(size=len(raw)):
                self.assertFalse(self.publish(raw))
                self.assertEqual(collect.previous(self.dest), previous)
                text = self.dest.read_text()
                self.assertIn("kubio_collection_success 0", text)
                self.assertNotIn("sensitive", text)
                self.assertNotIn("kubio_certificate_risk", text)
        with patch(
            "subprocess.check_output",
            side_effect=subprocess.TimeoutExpired("metrics", 4),
        ):
            self.assertFalse(collect.write(*self.args))
            self.assertEqual(collect.previous(self.dest), previous)

    def test_identity_stays_private(self):
        self.assertTrue(self.publish(FULL))
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o600)
        self.assertTrue(self.publish(FULL))
        self.assertTrue(self.publish(PREFIX + END))
        self.assertNotIn("kubio_certificate_risk", self.dest.read_text())
        self.assertTrue(self.publish(FULL.replace(b"87654321", b"76543210")))
        text = [s for s in self.dest.read_text().splitlines() if not s.startswith("#")]
        self.assertTrue(any('assignment="1"' in s for s in text))
        self.assertFalse(any("76543210" in s for s in text))

    def test_missing_zero_and_negative_margin(self):
        for expected in [None, 0, -7]:
            raw = FULL.removesuffix(END)
            if expected is not None:
                raw += f'kubio_certificate_retry_margin_seconds{{site="2",source="acme"}} {expected}\n'.encode()
            self.assertTrue(self.publish(raw + END))
            lines = [
                s
                for s in self.dest.read_text().splitlines()
                if "retry_margin_seconds" in s
            ]
            self.assertEqual(
                [int(s.split()[-1]) for s in lines],
                [] if expected is None else [expected],
            )

    def test_public_directory_and_symlink(self):
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            self.publish(FULL)
        self.root.chmod(0o700)
        self.dest.symlink_to("other")
        with self.assertRaises(ValueError):
            self.publish(FULL)
        self.assertTrue(self.dest.is_symlink())

    def test_failed_replacement_is_atomic(self):
        self.assertTrue(self.publish(FULL))
        prior = self.dest.read_bytes()
        with (
            patch("os.replace", side_effect=OSError("read only")),
            self.assertRaises(OSError),
        ):
            self.publish(PREFIX + END)
        self.assertEqual([self.dest], list(self.root.iterdir()))
        self.assertEqual(self.dest.read_bytes(), prior)


if __name__ == "__main__":
    unittest.main()
