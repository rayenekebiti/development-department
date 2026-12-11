"""Unit tests for tools/dev_check.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import dev_check  # noqa: E402


def _fake_completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["python"], returncode=returncode, stdout=stdout, stderr=stderr)


class TestStageConstantsAndCommands(unittest.TestCase):
    def test_exported_stage_tuples(self) -> None:
        self.assertEqual(
            dev_check.STAGES,
            ("lint", "contract", "unit", "integration", "perf", "security"),
        )
        self.assertEqual(
            dev_check.FAST_STAGES,
            ("lint", "contract", "unit-fast"),
        )

    def test_all_stage_commands_use_python_dash_b(self) -> None:
        for stage in (*dev_check.STAGES, "unit-fast"):
            cmds = dev_check.build_stage_commands(stage, ROOT, strict_tools=False)
            self.assertGreaterEqual(len(cmds), 1, msg=f"stage {stage} has no commands")
            for cmd in cmds:
                self.assertEqual(cmd[0], sys.executable)
                self.assertEqual(cmd[1], "-B")

    def test_lint_strict_tools_flag(self) -> None:
        non_strict = dev_check.build_stage_commands("lint", ROOT, strict_tools=False)
        strict = dev_check.build_stage_commands("lint", ROOT, strict_tools=True)
        self.assertNotIn("--strict-tools", non_strict[0])
        self.assertIn("--strict-tools", strict[0])

    def test_unit_fast_includes_expected_fast_targets(self) -> None:
        cmds = dev_check.build_stage_commands("unit-fast", ROOT)
        flat = " ".join(" ".join(c) for c in cmds)
        for expected in (
            "improve",
            "tests/test_lint_repo.py",
            "tests/test_mocks.py",
            "tests/test_dev_check.py",
            "tests/test_task_state.py",
        ):
            self.assertIn(expected, flat)

    def test_unit_dynamically_discovers_tests_and_excludes_non_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            for name in (
                "test_repository_contract.py",
                "test_integration_e2e.py",
                "test_performance.py",
                "test_security.py",
                "test_alpha.py",
                "test_future_feature.py",
            ):
                (tests_dir / name).write_text("", encoding="utf-8")

            cmds = dev_check.build_stage_commands("unit", root)
            first_cmd = cmds[0]
            self.assertIn("tests/test_alpha.py", first_cmd)
            self.assertIn("tests/test_future_feature.py", first_cmd)
            for excluded in (
                "tests/test_repository_contract.py",
                "tests/test_integration_e2e.py",
                "tests/test_performance.py",
                "tests/test_security.py",
            ):
                self.assertNotIn(excluded, first_cmd)

            flat = " ".join(" ".join(c) for c in cmds)
            self.assertIn("discover -s improve", flat)
            self.assertIn("discover -s optimize/tests -t .", flat)
            self.assertIn("discover -s observer/discovery/tests", flat)

    def test_unknown_stage_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            dev_check.build_stage_commands("nonexistent", ROOT)
        with self.assertRaises(ValueError):
            dev_check.run_stages(["lint", "nonexistent"], root=ROOT)


class TestCliParsingAndSelection(unittest.TestCase):
    def test_default_selects_fast(self) -> None:
        args = dev_check.parse_args([])
        stages, mode, strict = dev_check.resolve_selection(args)
        self.assertEqual(tuple(stages), dev_check.FAST_STAGES)
        self.assertEqual(mode, "fast")
        self.assertFalse(strict)

    def test_fast_flag(self) -> None:
        args = dev_check.parse_args(["--fast"])
        stages, mode, strict = dev_check.resolve_selection(args)
        self.assertEqual(tuple(stages), dev_check.FAST_STAGES)
        self.assertEqual(mode, "fast")
        self.assertFalse(strict)

    def test_full_flag(self) -> None:
        args = dev_check.parse_args(["--full"])
        stages, mode, strict = dev_check.resolve_selection(args)
        self.assertEqual(tuple(stages), dev_check.STAGES)
        self.assertEqual(mode, "full")
        self.assertFalse(strict)

    def test_ci_flag_enables_strict_tools(self) -> None:
        args = dev_check.parse_args(["--ci"])
        stages, mode, strict = dev_check.resolve_selection(args)
        self.assertEqual(tuple(stages), dev_check.STAGES)
        self.assertEqual(mode, "ci")
        self.assertTrue(strict)

    def test_repeated_stage_flag(self) -> None:
        args = dev_check.parse_args(["--stage", "lint", "--stage", "contract", "--strict-tools"])
        stages, mode, strict = dev_check.resolve_selection(args)
        self.assertEqual(stages, ["lint", "contract"])
        self.assertEqual(mode, "stage")
        self.assertTrue(strict)

    def test_unknown_stage_rejected_by_cli(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit) as ctx:
                dev_check.parse_args(["--stage", "does-not-exist"])
        self.assertNotEqual(ctx.exception.code, 0)

    def test_conflicting_mode_flags_rejected_by_cli(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit) as ctx:
                dev_check.parse_args(["--fast", "--full"])
        self.assertNotEqual(ctx.exception.code, 0)


class TestRunStagesExecution(unittest.TestCase):
    def test_fail_fast_stops_after_first_failure(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if len(calls) == 1:
                return _fake_completed(returncode=1, stderr="lint failed")
            return _fake_completed(returncode=0)

        out = io.StringIO()
        with mock.patch("dev_check.subprocess.run", side_effect=fake_run):
            with contextlib.redirect_stdout(out):
                rc = dev_check.run_stages(
                    ["lint", "contract", "security"],
                    fail_fast=True,
                    json_output=True,
                    root=ROOT,
                )

        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(len(payload["stages"]), 1)
        self.assertEqual(payload["stages"][0]["name"], "lint")
        self.assertFalse(payload["stages"][0]["ok"])
        self.assertEqual(payload["stages"][0]["returncode"], 1)

    def test_without_fail_fast_runs_all_stages(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if len(calls) == 1:
                return _fake_completed(returncode=1, stderr="lint failed")
            return _fake_completed(returncode=0)

        out = io.StringIO()
        with mock.patch("dev_check.subprocess.run", side_effect=fake_run):
            with contextlib.redirect_stdout(out):
                rc = dev_check.run_stages(
                    ["lint", "contract"],
                    fail_fast=False,
                    json_output=True,
                    root=ROOT,
                )

        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 2)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual([s["name"] for s in payload["stages"]], ["lint", "contract"])
        self.assertFalse(payload["stages"][0]["ok"])
        self.assertTrue(payload["stages"][1]["ok"])

    def test_json_output_structure(self) -> None:
        seen_envs: list[dict[str, str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            env = kwargs.get("env")
            if isinstance(env, dict):
                seen_envs.append(env)
            return _fake_completed(returncode=0, stdout="ok")

        out = io.StringIO()
        with mock.patch("dev_check.subprocess.run", side_effect=fake_run):
            with contextlib.redirect_stdout(out):
                rc = dev_check.run_stages(
                    list(dev_check.FAST_STAGES),
                    json_output=True,
                    root=ROOT,
                )

        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "fast")
        self.assertIsInstance(payload["total_duration_ms"], (int, float))
        self.assertEqual([s["name"] for s in payload["stages"]], list(dev_check.FAST_STAGES))
        for stage in payload["stages"]:
            self.assertEqual(
                set(stage.keys()),
                {"name", "ok", "returncode", "duration_ms", "commands"},
            )
            self.assertTrue(stage["ok"])
            self.assertEqual(stage["returncode"], 0)
            self.assertIsInstance(stage["duration_ms"], (int, float))
            self.assertIsInstance(stage["commands"], list)
            self.assertGreaterEqual(len(stage["commands"]), 1)

        self.assertTrue(all(env.get("DD_DEV_CHECK_ACTIVE") == "1" for env in seen_envs))

    def test_human_output_renders_summary_table(self) -> None:
        out = io.StringIO()
        with mock.patch("dev_check.subprocess.run", return_value=_fake_completed(returncode=0)):
            with contextlib.redirect_stdout(out):
                rc = dev_check.run_stages(["lint", "contract"], json_output=False, root=ROOT)

        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("lint", text)
        self.assertIn("contract", text)
        self.assertIn("PASS", text)
        self.assertIn("Total", text)


class TestLiveFastExecution(unittest.TestCase):
    def test_live_fast_mode_passes_and_emits_valid_json(self) -> None:
        if os.environ.get("DD_DEV_CHECK_ACTIVE") == "1":
            self.skipTest("Already running inside dev_check.py; skip nested live invocation")

        proc = subprocess.run(
            [sys.executable, "-B", str(TOOLS_DIR / "dev_check.py"), "--fast", "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "fast")
        self.assertEqual([s["name"] for s in payload["stages"]], list(dev_check.FAST_STAGES))
        self.assertGreater(payload["total_duration_ms"], 0)


if __name__ == "__main__":
    unittest.main()
