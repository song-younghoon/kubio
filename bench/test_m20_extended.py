"""L4 policy, configuration and checkpoint tests. No processes or sockets."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import m20_extended as l4
from plan import matrix, parse


class ManualOnly(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"])
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name, "result.json")
        self.flags = ["--profile", "extended", "--task", "formal", "--output", str(self.out)]
        self.args = l4.parse([*self.flags, "--dry-run"])

    def test_guard(self):
        for argv in [
            self.flags,
            self.flags[2:] + ["--run-l4"],
            self.flags + ["--run-l"],
            self.flags + ["--rate", "1", "--dry-run"],
            self.flags + ["--run-l4", "--dry-run"],
            self.flags + ["--task", "rate", "--dry-run"],
        ]:
            with (
                self.subTest(argv=argv),
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                l4.parse(argv)

    def test_requires_matching_dry_run(self):
        plan = l4.schedule(self.args)
        with (
            patch.object(l4, "manifest", return_value=plan),
            patch.object(l4, "compare") as compare,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(ValueError, "dry run"):
                l4.main([*self.flags, "--run-l4"])
            l4.main([*self.flags, "--dry-run"])
            compare.assert_not_called()
            self.assertFalse(self.out.exists())
            with self.assertRaisesRegex(ValueError, "changed plan"):
                l4.check_plan(self.args, dict(plan, idle=64))
            self.out.write_text('{"complete":true}')
            self.args.resume = True
            with self.assertRaisesRegex(ValueError, "already complete"):
                l4.check_plan(self.args, plan)

    def test_schedule_matches_extended_matrix(self):
        for task, count in (("formal", 65), ("tuned", 65), ("rate", 25)):
            self.args.task = task
            self.args.rate = 14000 if task == "rate" else None
            plan = l4.schedule(self.args)
            with contextlib.redirect_stdout(io.StringIO()):
                cfg, _, _, _ = parse(
                    [
                        "--profile",
                        "extended",
                        "--dry-run",
                        "--cases",
                        *plan["cases"],
                        "--rate",
                        str(plan["rate"]),
                    ]
                )
            self.assertEqual(len(list(matrix(cfg))), plan["samples"])
            self.assertEqual(plan["samples"], count)
            self.assertEqual(plan["estimate_s"], count * 76 + 6)

    def test_templates_revert_and_change_only_idle(self):
        original = l4.ADAPTERS.copy()
        base = self.out.parent
        for name, (filename, old, new) in l4.IDLE.items():
            values = (
                base,
                "127.0.0.1:18080",
                "127.0.0.1:18443",
                "127.0.0.1:19999",
                base / "cert",
                base / "key",
            )
            original[name](*values)
            before = (base / filename).read_text()
            self.assertEqual(before.count(old), 1)
            with l4.tuned_adapters():
                l4.ADAPTERS[name](*values)
                self.assertEqual((base / filename).read_text(), before.replace(old, new))
            self.assertEqual(l4.ADAPTERS, original)

    def test_native_resume(self):
        self.args.resume = True
        for task, script in (("steady", "soak.py"), ("connections", "connections.py")):
            self.args.task = task
            with patch.object(os, "execv") as execute:
                l4.legacy(self.args, l4.schedule(self.args))
            cmd = execute.call_args.args[1]
            self.assertEqual(Path(cmd[2]).name, script)
            self.assertEqual(cmd[-5:], ["--profile", "extended", "--output", str(self.out), "--resume"])

    def test_failure_resumes_only_completed_rounds(self):
        self.args.task = "failure"
        plan = dict(l4.schedule(self.args), samples=2)
        calls = []

        def fake(script, path):
            calls.append(script)
            path.write_text(script)
            if len(calls) == 4:
                raise InterruptedError()
            return l4.digest(path)

        with (
            patch.object(l4, "run_test", side_effect=fake),
            patch.object(l4, "exclusive", contextlib.nullcontext),
        ):
            with self.assertRaises(InterruptedError):
                l4.local(self.args, plan)
            self.args.resume = True
            row = json.loads(self.out.read_text())["rows"][0]
            log = self.out.parent / row["logs"]["proxy.py"]["path"]
            log.write_text("tampered")
            with self.assertRaisesRegex(ValueError, "corrupt"):
                l4.local(self.args, plan)
            log.write_text("proxy.py")
            l4.local(self.args, plan)
            self.assertEqual(calls, ["proxy.py", "reload.py"] * 3)
            data = json.loads(self.out.read_text())
            self.assertTrue(data["complete"])
            self.assertEqual(data["rows"][0], row)
            self.assertEqual(len(data["interrupted"]), 1)
            self.assertIn("InterruptedError", data["interrupted"][0]["error"])

    def test_wrong_release_denied_before_run(self):
        self.args.task = "failure"
        with (
            patch.dict(os.environ, KUBIO_WORK=str(self.out.parent)),
            patch.object(l4, "digest", return_value="wrong"),
            self.assertRaisesRegex(ValueError, "pinned release"),
        ):
            l4.manifest(self.args)

    def test_interrupted_memory_is_not_spliced(self):
        self.args.task = "memory"
        self.args.resume = True
        plan = l4.schedule(self.args)
        self.out.write_text(json.dumps({"plan": plan, "rows": [], "active": {"pid": 1, "cycles": [1]}}))

        def fresh(_, data, folder):
            self.assertFalse(data["rows"])
            self.assertNotIn("active", data)
            data["rows"].append({"pid": 2, "cycles": list(range(48))})

        with (
            patch.object(l4, "memory", side_effect=fresh),
            patch.object(l4, "exclusive", contextlib.nullcontext),
            patch.dict(os.environ, KUBIO_WORK=str(self.out.parent)),
        ):
            l4.local(self.args, plan)
        data = json.loads(self.out.read_text())
        self.assertEqual(data["interrupted"], [{"pid": 1, "cycles": [1]}])
        self.assertEqual([r["pid"] for r in data["rows"]], [2])
