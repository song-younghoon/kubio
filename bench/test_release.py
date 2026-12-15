"""Release fail-closed tests. No training or server execution."""

import copy
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release
from release_build import ROOT, checked_channel, command, private_env, save

EVIDENCE = ROOT / "bench/results/m19"


class Pipeline(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=os.environ["TMPDIR"])
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.raw = self.work / "raw"
        self.raw.mkdir()
        self.profile = self.work / "merged.profdata"

    def test_isolation(self):
        for key in (
            "RUSTFLAGS",
            "CARGO_PROFILE_RELEASE_LTO",
            "CARGO_ENCODED_RUSTFLAGS",
            "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS",
            "CFLAGS",
            "LLVM_PROFILE_FILE",
        ):
            with patch.dict(os.environ, {key: "unexpected"}):
                with self.assertRaisesRegex(ValueError, key):
                    private_env(self.work)
        (self.work / "cargo").mkdir()
        (self.work / "cargo/config.toml").touch()
        with self.assertRaisesRegex(ValueError, "Cargo settings"):
            private_env(self.work)

    def test_flags(self):
        dirs = set()
        for a in "ALIP":
            cmd, env = command(self.work, a, a)
            dirs.add(env.pop("CARGO_TARGET_DIR"))
            self.assertIn("--locked", cmd)
            if a == "A":
                self.assertNotIn("--target", cmd)
                self.assertFalse(env)
                continue
            self.assertIn("--target", cmd)
            if a == "I":
                self.assertTrue(env.pop("RUSTFLAGS").startswith("-Cprofile-generate=/"))
            if a == "P":
                self.assertTrue(env.pop("RUSTFLAGS").startswith("-Cprofile-use=/"))
            if a == "L":
                parent = env
            self.assertEqual(parent, env)
        self.assertEqual(len(dirs), 4)

    def test_pinned_channel(self):
        pin = self.work / "rust-toolchain.toml"
        pin.write_text('[toolchain]\nchannel="1.2.3"\n')
        rust = "release: 1.2.3\nLLVM version: 20.0.0"
        cargo = "cargo 1.2.3 (build)"
        self.assertEqual(checked_channel(pin, rust, cargo), "1.2.3")
        for arg in [(rust, "cargo 1.2.31 (build)"), ("release: 1.2.3-beta", cargo)]:
            with self.assertRaisesRegex(ValueError, "rustc and cargo"):
                checked_channel(pin, *arg)
        for channel in ("stable", "1.2", "1.2.3-beta"):
            pin.write_text(f'[toolchain]\nchannel="{channel}"\n')
            with self.assertRaisesRegex(ValueError, "exact stable"):
                checked_channel(pin, rust, cargo)

    def test_profdata_version(self):
        for version in ("23.1.50", "22.1.8", "23.1", "23.1.5-rust-1.100.1-stable"):
            values = [str(self.work), "LLVM version " + version, "LLVM version: 23.1.5"]
            with (
                patch.dict(os.environ, {"LLVM_PROFDATA": "/bin/true"}),
                patch.object(release, "output", side_effect=values),
            ):
                if version.startswith("23.1.5-"):
                    tool, _, info = release.profdata(self.work)
                    self.assertEqual(info["path"], str(tool))
                else:
                    with self.assertRaisesRegex(ValueError, "LLVM mismatch"):
                        release.profdata(self.work)

    def test_plan_rejects_stale_inputs_without_fetch(self):
        current = {"toolchain": {"channel": "1.2.3"}, "build_inputs": {"pin": "now"}}
        with (
            patch.object(release, "inputs", return_value=current),
            patch.object(release, "prepare") as prepare,
            patch.object(release, "profdata") as tool,
            patch("builtins.print"),
        ):
            release.preflight(self.work, ["baseline"], None)
            self.assertFalse((self.work / "inputs.json").exists())
            save(self.work / "inputs.json", dict(current, build_inputs={"pin": "old"}))
            with self.assertRaisesRegex(ValueError, "input drift"):
                release.preflight(self.work, ["baseline"], None)
            prepare.assert_not_called()
            tool.assert_not_called()

    def test_plan_rejects_m19_bundle_before_import(self):
        old = json.loads((EVIDENCE / "profile.json").read_text())
        current = dict(old["inputs"], build_inputs={"pin": "different"})
        current["toolchain"] = dict(old["inputs"]["toolchain"], channel="1.2.3")
        with (
            patch.object(release, "inputs", return_value=current),
            patch.object(release, "profdata", return_value=(None, None, old["llvm"])),
            patch.object(release, "training_inputs", return_value=old["training"]),
            patch.object(release, "inspect") as inspect,
            patch("builtins.print"),
            self.assertRaisesRegex(ValueError, "incompatible profile"),
        ):
            release.preflight(self.work, ["build"], EVIDENCE)
        inspect.assert_not_called()
        self.assertFalse(self.profile.exists())
        self.assertFalse((self.work / "profile.json").exists())

    def test_empty_stale_and_replaced(self):
        for state in ("empty", "zero", "extra", "changed"):
            with self.subTest(state=state):
                p = self.raw / "this.profraw"
                if state == "zero":
                    p.touch()
                if state == "extra":
                    p.write_bytes(b"now")
                    (self.raw / "old.profraw").write_bytes(b"old")
                if state == "changed":
                    (self.raw / "old.profraw").unlink()
                    p.write_bytes(b"different")
                with self.assertRaises(ValueError):
                    release.merge(
                        self.raw, {"this.profraw": "saved"}, self.profile, Path("/bin/true"), {}
                    )

    def test_merge_failure(self):
        (self.raw / "only.profraw").write_bytes(b"junk")
        with self.assertRaises(subprocess.CalledProcessError):
            release.merge(
                self.raw, release.raw_files(self.raw), self.profile, Path("/bin/false"), {}
            )
        self.assertFalse(self.profile.exists())
        self.assertFalse(self.profile.with_suffix(".pending").exists())

    def test_no_counts_or_no_proxy(self):
        for text in (
            "",
            "Total functions: 0",
            "Total functions: 1\nMaximum function count: 0",
            "Total functions: 1\nMaximum function count: 3",
        ):
            with self.assertRaises(ValueError):
                release.profile_summary(text)

    def test_damaged_profdata(self):
        self.profile.touch()
        with self.assertRaises(ValueError):
            release.inspect(self.profile, Path("/bin/true"), {})
        self.profile.write_bytes(b"not a profile")
        with self.assertRaises(subprocess.CalledProcessError):
            release.inspect(self.profile, Path("/bin/false"), {})

    def test_reject_incompatible_manifest(self):
        rec = json.loads((EVIDENCE / "profile.json").read_text())

        def validate(r):
            release.validate_manifest(r, rec["inputs"], self.profile, rec["llvm"])

        with patch.object(release, "sha", return_value=rec["profile_sha256"]):
            # Patch only the historical training inputs. This test needs no matching host toolchain.
            with patch.object(release, "training_inputs", return_value=rec["training"]):
                validate(rec)
                for field in ("version", "sha256"):
                    bad = copy.deepcopy(rec)
                    bad["llvm"][field] = "modified"
                    with self.assertRaises(ValueError):
                        validate(bad)
                for field in ("target", "features", "profile", "rust", "linker"):
                    bad = copy.deepcopy(rec)
                    bad["inputs"]["toolchain"][field] = "different"
                    with self.assertRaises(ValueError):
                        validate(bad)
                for field in ("inputs", "arm", "command"):
                    bad = copy.deepcopy(rec)
                    bad["instrument"][field] = "modified"
                    with self.assertRaises(ValueError):
                        validate(bad)
                for key in ("training", "profile_sha256", "inputs"):
                    with self.assertRaises(ValueError):
                        validate(dict(rec, **{key: "modified"}))
                for key, value in [("exit_code", 1), ("requests", 0), ("sha256", "different")]:
                    with self.assertRaises(ValueError):
                        validate(dict(rec, run=dict(rec["run"], **{key: value})))

    def test_reject_kubio_warnings(self):
        record = {"arm": "P", "inputs": {}, "sha256": "expected", "kubio_warnings": 1}
        save(self.work / "P.json", record)
        with (
            patch.object(release, "inputs", return_value={}),
            patch.object(release, "sha", return_value="expected"),
        ):
            with self.assertRaisesRegex(ValueError, "counters"):
                release.artifact(self.work, "P")

    def test_resume_skips_no_verification(self):
        self.assertFalse(release.resume(self.work, "verify"))
        with patch.object(release, "checked_profile") as check:
            save(self.work / "profile.json", {})
            self.assertTrue(release.resume(self.work, "merge"))
            check.assert_called_once_with(self.work)

    def test_training_process_failure(self):
        import m19_train

        cfg = {"origin": "expected", "training": {}}
        with (
            patch.object(release, "artifact", return_value={"sha256": "I"}),
            patch.object(release, "sha", return_value="expected"),
            patch.object(release, "training_inputs", return_value={}),
            patch.object(m19_train, "train", side_effect=RuntimeError("premature exit")),
        ):
            with self.assertRaisesRegex(RuntimeError, "premature exit"):
                release.train(self.work, cfg)
            self.assertFalse((self.work / "train.json").exists())
            self.assertFalse(self.profile.exists())
            with self.assertRaises(FileExistsError):
                release.train(self.work, cfg)

    def test_missing_profile_never_builds_release(self):
        save(self.work / "inputs.json", {})
        with (
            patch.object(release, "inputs", return_value={}),
            patch.object(release, "build") as build,
        ):
            with self.assertRaises(FileNotFoundError):
                release.one(self.work, "build")
            build.assert_not_called()
            self.assertFalse((self.work / "P.json").exists())


if __name__ == "__main__":
    unittest.main()
