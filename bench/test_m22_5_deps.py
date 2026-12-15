import json
import tempfile
import unittest
from pathlib import Path

from m22_5_deps import SOURCE, classify, excludes, index_entry


class InventoryTests(unittest.TestCase):
    def test_cargo_upper_bounds(self):
        for req, allowed, outside in (
            ("^0.0.8", "0.0.8", "0.0.9"),
            ("^0.0", "0.0.9", "0.1.0"),
            ("^0.2.1", "0.2.7", "0.3.0"),
            ("^1.2", "1.99.0", "2.0.0"),
            (">=0.2, <1", "0.9.0", "1.0.0"),
        ):
            self.assertFalse(excludes(req, allowed))
            self.assertTrue(excludes(req, outside))
        self.assertFalse(excludes("*", "10.0.0"))

    def test_latest_stable_and_checksum(self):
        versions = ("1.1.9", "1.1.10+meta-1", "1.1.11", "2.0.0-rc.1")
        records = [{"vers": v, "cksum": v, "yanked": v == "1.1.11"} for v in versions]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "foo").write_text(json.dumps({"records": records}))
            entry = index_entry(Path(tmp), "foo", set(versions))
        self.assertEqual(entry["latest"], "1.1.10+meta-1")
        row = {
            "name": "foo",
            "version": "1.1.9",
            "source": SOURCE,
            "checksum": "1.1.9",
            "parents": [{"direct": True, "parent": "rust-origin", "req": "^1"}],
        }
        args = ({"foo@1.1.9": row}, {"foo": entry})
        self.assertEqual(classify(*args)["counts"]["unverified"], 1)
        self.assertEqual(
            classify(*args, {"foo@1.1.10+meta-1"})["direct"]["superseded"], 1
        )
        row["checksum"] = "wrong"
        with self.assertRaisesRegex(ValueError, "checksum"):
            classify(*args)
        row.update(version="1.1.11", checksum="1.1.11")
        with self.assertRaisesRegex(ValueError, "yanked"):
            classify(*args)
