#!/usr/bin/env python3
"""Tests for codex_worker.py."""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_worker as cw  # noqa: E402


FAKE_CODEX = """#!__PYTHON__
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
record = Path(os.environ["FAKE_CODEX_RECORD"])
record.write_text(json.dumps({"argv": args, "cwd": os.getcwd()}), encoding="utf-8")
mode = os.environ.get("FAKE_CODEX_MODE")
if mode != "resume-rollout":
    print(json.dumps({"type": "thread.started", "thread_id": "thread-123"}), flush=True)
if mode in ("retry", "active", "resume-rollout"):
    for i in range(20):
        if mode == "retry":
            print("reconnecting", file=sys.stderr, flush=True)
            print(json.dumps({"type": "item.completed", "item": {"type": "error"}}), flush=True)
        elif mode == "active":
            print(json.dumps({"type": "item.updated", "item": {"type": "todo_list"}}), flush=True)
        else:
            with open(os.environ["FAKE_ROLLOUT"], "a") as rollout:
                print(json.dumps({"type": "response_item", "payload": {"type": "function_call_output"}}), file=rollout)
        time.sleep(0.12)
if mode == "fail":
    print(json.dumps({"type": "turn.failed", "error": {"message": "failed turn"}}))
    sys.exit(1)
out_idx = args.index("-o") + 1
Path(args[out_idx]).write_text(
    json.dumps({"status": "completed", "message": "ok"}),
    encoding="utf-8",
)
print(json.dumps({"type": "turn.completed"}))
""".replace("__PYTHON__", sys.executable)


class CodexWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="codex-worker-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.work = self.tmp / "work"
        self.extra = self.tmp / "extra"
        self.work.mkdir()
        self.extra.mkdir()
        self.record = self.tmp / "recorded.json"
        self.fake = self.tmp / "fake-codex"
        self.fake.write_text(FAKE_CODEX, encoding="utf-8")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IEXEC)
        self.env = {
            "CODEX_REVIEW_CODEX_BIN": str(self.fake),
            "CODEX_HOME": str(self.tmp / "codex-home"),
            "FAKE_CODEX_RECORD": str(self.record),
        }

    def run_cli(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sys, "argv", ["codex_worker.py", *argv]):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    code = cw.main()
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else 2
        return code, stdout.getvalue(), stderr.getvalue()

    def recorded_argv(self):
        return json.loads(self.record.read_text(encoding="utf-8"))["argv"]

    def test_start_defaults_to_read_only(self):
        code, out, _ = self.run_cli("start", "--cd", str(self.work), "hello")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "completed")
        argv = self.recorded_argv()
        self.assertEqual(argv[:3], ["exec", "-s", "read-only"])
        self.assertNotIn("--add-dir", argv)

    def test_idle_timeout_preserves_thread_and_settings_with_unread_large_prompt(self):
        result = subprocess.run(
            [sys.executable, str(Path(cw.__file__)), "start", "--cd", str(self.work), "--timeout", "0",
             "--idle-timeout", "1", "--model", "selected-model", "--effort", "max", "-"],
            input="x" * (1024 * 1024), text=True, capture_output=True, timeout=8,
            env=dict(os.environ, **self.env, FAKE_CODEX_MODE="retry"),
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        failed = json.loads(result.stdout)
        self.assertEqual((failed["status"], failed["reason"], failed["thread_id"]), ("failed", "idle_timeout", "thread-123"))
        for detail in ("idle timeout", "elapsed", "idle", "last activity events.jsonl"):
            self.assertIn(detail, failed["message"])
        code, _, _ = self.run_cli("reply", "--timeout", "0", "--idle-timeout", "0", failed["thread_id"], "continue")
        self.assertEqual(code, 0)
        self.assertIn("selected-model", self.recorded_argv())
        self.assertIn('model_reasoning_effort="max"', self.recorded_argv())

    def test_failed_turn_also_saves_explicit_settings(self):
        self.env["FAKE_CODEX_MODE"] = "fail"
        code, out, _ = self.run_cli("start", "--effort", "high", "try")
        self.assertEqual(code, 1)
        failed = json.loads(out)
        self.assertNotIn("reason", failed)
        self.assertEqual(failed["message"], "failed turn")
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(cw.thread_settings(failed["thread_id"]), {"model": None, "effort": "high"})

    def test_periodic_events_extend_only_idle_deadline(self):
        self.env["FAKE_CODEX_MODE"] = "active"
        for total, code_expected in (("0", 0), ("2", 1)):
            with self.subTest(total=total):
                code, out, _ = self.run_cli("start", "--idle-timeout", "1", "--timeout", total, "work")
                self.assertEqual(code, code_expected, out)
                result = json.loads(out)
                if code_expected:
                    self.assertEqual(result["reason"], "timeout")
                    self.assertIn("2s total", result["message"])
                else:
                    self.assertEqual(result["status"], "completed")
                    self.assertNotIn("reason", result)

    def test_reply_follows_growth_in_original_rollout_without_new_thread_event(self):
        path = Path(self.env["CODEX_HOME"]) / "sessions/2001/01/01/rollout-original.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "thread-123"}}) + "\n")
        self.env.update(FAKE_CODEX_MODE="resume-rollout", FAKE_ROLLOUT=str(path))
        code, out, _ = self.run_cli("reply", "--idle-timeout", "1", "--timeout", "0", "thread-123", "continue")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["thread_id"], "thread-123")

    def test_negative_timeouts_rejected_on_start_and_reply(self):
        for command, positional in (("start", ["task"]), ("reply", ["thread-123", "task"])):
            for flag in ("--idle-timeout", "--timeout"):
                with self.subTest(command=command, flag=flag):
                    code, _, err = self.run_cli(command, flag, "-1", *positional)
                    self.assertEqual(code, 2)
                    self.assertIn(f"{flag}: must be non-negative", err)

    def test_every_turn_pins_the_default_service_tier(self):
        tier = 'service_tier="default"'
        for argv in (
            ("start", "--cd", str(self.work), "hello"),
            ("reply", "--cd", str(self.work), "thread-123", "follow up"),
        ):
            code, _, _ = self.run_cli(*argv)
            self.assertEqual(code, 0)
            recorded = self.recorded_argv()
            self.assertEqual(recorded[recorded.index(tier) - 1], "-c")

    def test_write_and_add_dir_before_resume(self):
        extra2 = self.tmp / "extra2"
        extra2.mkdir()
        code, _, _ = self.run_cli(
            "reply", "--cd", str(self.work), "--write",
            "--add-dir", str(self.extra), "--add-dir", str(extra2),
            "thread-123", "follow up",
        )
        self.assertEqual(code, 0)
        argv = self.recorded_argv()
        self.assertEqual(
            argv[:9],
            [
                "exec", "-s", "workspace-write",
                "--add-dir", str(self.extra.resolve()),
                "--add-dir", str(extra2.resolve()),
                "resume", "thread-123",
            ],
        )

    def test_sandbox_danger_full_access_not_persisted(self):
        code, _, _ = self.run_cli(
            "start", "--cd", str(self.work), "--sandbox", "danger-full-access",
            "--model", "gpt-6.2-astra", "--effort", "xhigh", "build",
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.recorded_argv()[:3], ["exec", "-s", "danger-full-access"])

        code, _, _ = self.run_cli("reply", "--cd", str(self.work), "thread-123", "next")
        self.assertEqual(code, 0)
        argv = self.recorded_argv()
        self.assertEqual(argv[:3], ["exec", "-s", "read-only"])
        self.assertIn("gpt-6.2-astra", argv)

    def test_mutually_exclusive_write_and_sandbox(self):
        code, _, err = self.run_cli("start", "--write", "--sandbox", "read-only", "hi")
        self.assertEqual(code, 2)
        self.assertIn("not allowed with argument", err)

    def test_add_dir_requires_workspace_write(self):
        code, _, err = self.run_cli("start", "--add-dir", str(self.extra), "hi")
        self.assertEqual(code, 2)
        self.assertIn("--add-dir requires workspace-write", err)

        code, _, err = self.run_cli(
            "start", "--sandbox", "danger-full-access", "--add-dir", str(self.extra), "hi"
        )
        self.assertEqual(code, 2)
        self.assertIn("--add-dir requires workspace-write", err)

    def _write_catalogue(self):
        codex_home = Path(self.env["CODEX_HOME"])
        codex_home.mkdir(parents=True, exist_ok=True)
        (codex_home / "models_cache.json").write_text(
            json.dumps({
                "models": [
                    {
                        "slug": "gpt-6.2-sol",
                        "display_name": "gpt-6.2-sol",
                        "visibility": "list",
                        "priority": 1,
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [
                            {"effort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra")
                        ],
                    },
                    {
                        "slug": "gpt-6.2-astra",
                        "display_name": "gpt-6.2-astra",
                        "visibility": "list",
                        "priority": 2,
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [
                            {"effort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra")
                        ],
                    },
                    {
                        "slug": "gpt-6.1-sol",
                        "display_name": "gpt-6.1-sol",
                        "visibility": "list",
                        "priority": 5,
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "xhigh"}, {"effort": "max"}],
                    },
                ]
            }),
            encoding="utf-8",
        )

    def test_quota_subcommand_aliases_and_persistence(self):
        self._write_catalogue()
        code, out, _ = self.run_cli("quota", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["mode"], "normal")
        self.assertEqual(data["tiers"]["mid"], {"model": "gpt-6.2-sol", "effort": "xhigh"})
        self.assertEqual(data["tiers"]["high"], {"model": "gpt-6.2-astra", "effort": "xhigh"})
        self.assertEqual(data["tiers"]["max"], {"model": "gpt-6.2-astra", "effort": "max"})

        for raw, canonical in (
            ("low", "save"),
            ("limited", "save"),
            ("save", "save"),
            ("HIGH", "burn"),
            ("abundant", "burn"),
            ("burn", "burn"),
            ("default", "normal"),
            ("balanced", "normal"),
        ):
            with self.subTest(raw=raw):
                code, out, err = self.run_cli("quota", raw, "--json")
                self.assertEqual(code, 0, err)
                data = json.loads(out)
                self.assertEqual(data["mode"], canonical)
                self.assertEqual(data["saved"], canonical)

        code, _, err = self.run_cli("quota", "bogus")
        self.assertEqual(code, 2)
        self.assertIn("unknown quota mode", err)

    def test_start_and_reply_tier_resolution_across_quota_modes(self):
        self._write_catalogue()
        expected = {
            "save": {
                "mid": ("gpt-6.2-sol", "xhigh"),
                "high": ("gpt-6.2-sol", "max"),
                "max": ("gpt-6.2-astra", "xhigh"),
            },
            "normal": {
                "mid": ("gpt-6.2-sol", "xhigh"),
                "high": ("gpt-6.2-astra", "xhigh"),
                "max": ("gpt-6.2-astra", "max"),
            },
            "burn": {
                "mid": ("gpt-6.2-astra", "xhigh"),
                "high": ("gpt-6.2-astra", "max"),
                "max": ("gpt-6.2-astra", "max"),
            },
        }
        for mode, mapping in expected.items():
            code, _, err = self.run_cli("quota", mode)
            self.assertEqual(code, 0, err)
            for tier, (exp_model, exp_effort) in mapping.items():
                with self.subTest(mode=mode, tier=tier):
                    code, out, _ = self.run_cli("start", "--cd", str(self.work), "--tier", tier, "do task")
                    self.assertEqual(code, 0, out)
                    res = json.loads(out)
                    self.assertEqual((res["model"], res["effort"]), (exp_model, exp_effort))
                    argv = self.recorded_argv()
                    self.assertIn(exp_model, argv)
                    self.assertIn(f'model_reasoning_effort="{exp_effort}"', argv)

        # Chinese tier aliases & reply preserving saved tier-resolved settings
        self.run_cli("quota", "low")
        code, out, _ = self.run_cli("start", "--cd", str(self.work), "--tier", "高", "plan")
        self.assertEqual(code, 0, out)
        res = json.loads(out)
        self.assertEqual((res["model"], res["effort"]), ("gpt-6.2-sol", "max"))

        # Even if quota switches to burn, plain reply reuses thread's saved model/effort
        self.run_cli("quota", "burn")
        code, out, _ = self.run_cli("reply", "--cd", str(self.work), res["thread_id"], "continue")
        self.assertEqual(code, 0, out)
        res2 = json.loads(out)
        self.assertEqual((res2["model"], res2["effort"]), ("gpt-6.2-sol", "max"))

        # Explicit --tier on reply updates the thread under the new quota mode
        code, out, _ = self.run_cli("reply", "--cd", str(self.work), "--tier", "中", res["thread_id"], "upgrade")
        self.assertEqual(code, 0, out)
        res3 = json.loads(out)
        self.assertEqual((res3["model"], res3["effort"]), ("gpt-6.2-astra", "xhigh"))

    def test_explicit_model_or_effort_overrides_tier_and_env_overrides_file(self):
        self._write_catalogue()
        self.run_cli("quota", "save")
        code, out, _ = self.run_cli(
            "start", "--cd", str(self.work), "--tier", "mid", "--effort", "low", "quick"
        )
        self.assertEqual(code, 0, out)
        res = json.loads(out)
        self.assertEqual((res["model"], res["effort"]), ("gpt-6.2-sol", "low"))

        self.env["CODEX_QUOTA_MODE"] = "high"
        code, out, _ = self.run_cli("start", "--cd", str(self.work), "--tier", "mid", "heavy")
        self.assertEqual(code, 0, out)
        res = json.loads(out)
        self.assertEqual((res["model"], res["effort"]), ("gpt-6.2-astra", "xhigh"))

    def test_tier_without_model_cache_fails_cleanly(self):
        code, out, _ = self.run_cli("start", "--cd", str(self.work), "--tier", "high", "task")
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertEqual(res["status"], "failed")
        self.assertIn("no model catalogue found", res["message"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
