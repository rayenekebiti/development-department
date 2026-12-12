"""Performance and latency budget tests for Claude and Gemini/Antigravity hot paths."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from typing import Callable, Mapping
import unittest
from unittest import mock
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO_ROOT / "tools"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import lint_repo  # noqa: E402
from tests.mocks import MockLangfuseServer, TempGitRepo  # noqa: E402

PRETOOL_BUDGET_MS = 150.0
LINT_REPO_BUDGET_MS = 1500.0
PRETOOL_RUNS = 5


def perf_multiplier(env: Mapping[str, str] | None = None) -> float:
    """Return the latency budget multiplier from DD_PERF_MULTIPLIER (default 1.0)."""
    source = os.environ if env is None else env
    raw = source.get("DD_PERF_MULTIPLIER", "").strip()
    if not raw:
        return 1.0
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid DD_PERF_MULTIPLIER value: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"DD_PERF_MULTIPLIER must be a finite positive number, got {raw!r}")
    return value


def measure_p95_ms(fn: Callable[[], object], runs: int = 5) -> float:
    """Execute ``fn`` ``runs`` times and return the 95th-percentile latency in milliseconds."""
    if runs < 1:
        raise ValueError(f"runs must be >= 1, got {runs}")
    samples_ms: list[float] = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        samples_ms.append((time.perf_counter() - start) * 1000.0)
    samples_ms.sort()
    index = min(len(samples_ms) - 1, max(0, math.ceil(0.95 * len(samples_ms)) - 1))
    return samples_ms[index]


def _run_hook_subprocess(
    script: Path,
    payload: dict[str, object],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, "-B", "-I", str(script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(cwd if cwd is not None else REPO_ROOT),
        env=merged_env,
        timeout=10,
        check=False,
    )


class PerfHelperTests(unittest.TestCase):
    def test_perf_multiplier_defaults_to_one_when_unset_or_blank(self) -> None:
        self.assertEqual(perf_multiplier({}), 1.0)
        self.assertEqual(perf_multiplier({"DD_PERF_MULTIPLIER": "   "}), 1.0)

    def test_perf_multiplier_parses_positive_override(self) -> None:
        self.assertEqual(perf_multiplier({"DD_PERF_MULTIPLIER": "2.0"}), 2.0)
        self.assertEqual(perf_multiplier({"DD_PERF_MULTIPLIER": "1.5"}), 1.5)

    def test_perf_multiplier_rejects_invalid_or_non_positive_values(self) -> None:
        for bad in ("0", "-1", "abc", "nan", "inf"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                perf_multiplier({"DD_PERF_MULTIPLIER": bad})

    def test_measure_p95_ms_computes_nearest_rank_percentile_deterministically(self) -> None:
        # 5 runs with durations: 10ms, 50ms, 20ms, 40ms, 30ms -> sorted [10, 20, 30, 40, 50], p95 = 50ms
        ticks = iter([0.000, 0.010, 1.000, 1.050, 2.000, 2.020, 3.000, 3.040, 4.000, 4.030])
        calls = 0

        def work() -> None:
            nonlocal calls
            calls += 1

        with mock.patch.object(time, "perf_counter", side_effect=lambda: next(ticks)):
            p95 = measure_p95_ms(work, runs=5)

        self.assertEqual(calls, 5)
        self.assertAlmostEqual(p95, 50.0, places=6)

    def test_measure_p95_ms_rejects_zero_runs(self) -> None:
        with self.assertRaises(ValueError):
            measure_p95_ms(lambda: None, runs=0)


class PreToolUseLatencyBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.multiplier = perf_multiplier()
        self.budget_ms = PRETOOL_BUDGET_MS * self.multiplier

    def test_claude_live_key_guard_cold_subprocess_p95_within_budget(self) -> None:
        script = REPO_ROOT / "hooks" / "live_key_guard.py"
        payload: dict[str, object] = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_input": {
                "file_path": "app/config.py",
                "content": "STRIPE_KEY = 'sk_test_1234567890abcdef'\n",
            },
        }

        def invoke() -> None:
            proc = _run_hook_subprocess(script, payload)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(proc.stdout.strip(), "", msg=f"unexpected deny output: {proc.stdout}")

        p95_ms = measure_p95_ms(invoke, runs=PRETOOL_RUNS)
        self.assertLessEqual(
            p95_ms,
            self.budget_ms,
            msg=(
                f"hooks/live_key_guard.py cold-subprocess p95 {p95_ms:.1f}ms "
                f"exceeded budget {self.budget_ms:.1f}ms (multiplier={self.multiplier})"
            ),
        )

    def test_agy_live_key_guard_cold_subprocess_p95_within_budget(self) -> None:
        script = REPO_ROOT / "agy-plugin" / "hooks" / "agy_live_key_guard.py"
        payload: dict[str, object] = {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": "app/config.py",
                    "Content": "STRIPE_KEY = 'sk_test_1234567890abcdef'\n",
                },
            },
        }

        def invoke() -> None:
            proc = _run_hook_subprocess(script, payload, cwd=REPO_ROOT / "agy-plugin")
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out.get("decision"), "allow")

        p95_ms = measure_p95_ms(invoke, runs=PRETOOL_RUNS)
        self.assertLessEqual(
            p95_ms,
            self.budget_ms,
            msg=(
                f"agy-plugin/hooks/agy_live_key_guard.py cold-subprocess p95 {p95_ms:.1f}ms "
                f"exceeded budget {self.budget_ms:.1f}ms (multiplier={self.multiplier})"
            ),
        )

    def test_agy_readonly_guard_cold_subprocess_p95_within_budget(self) -> None:
        script = REPO_ROOT / "agy-plugin" / "hooks" / "agy_readonly_guard.py"
        payload: dict[str, object] = {
            "hookEventName": "PreToolUse",
            "conversationId": "perf-child-1",
            "rootConversationId": "perf-root-1",
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git status"},
            },
        }

        with tempfile.TemporaryDirectory(prefix="dd-perf-role-") as role_dir:
            env = {"AGY_ROLE_STATE_DIR": role_dir}

            def invoke() -> None:
                proc = _run_hook_subprocess(
                    script,
                    payload,
                    cwd=REPO_ROOT / "agy-plugin",
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                out = json.loads(proc.stdout)
                self.assertEqual(out.get("decision"), "allow")

            p95_ms = measure_p95_ms(invoke, runs=PRETOOL_RUNS)

        self.assertLessEqual(
            p95_ms,
            self.budget_ms,
            msg=(
                f"agy-plugin/hooks/agy_readonly_guard.py cold-subprocess p95 {p95_ms:.1f}ms "
                f"exceeded budget {self.budget_ms:.1f}ms (multiplier={self.multiplier})"
            ),
        )

    def test_claude_test_integrity_guard_cold_subprocess_p95_within_budget(self) -> None:
        script = REPO_ROOT / "hooks" / "test_integrity_guard.py"
        cases: list[tuple[str, dict[str, object]]] = [
            (
                "non-test Write",
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(REPO_ROOT),
                    "tool_input": {
                        "file_path": "app/service.py",
                        "content": "def compute(x: int) -> int:\n    return x + 1\n",
                    },
                },
            ),
            (
                "benign Bash",
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(REPO_ROOT),
                    "tool_input": {"command": "git status"},
                },
            ),
        ]

        for label, payload in cases:
            with self.subTest(case=label):
                def invoke() -> None:
                    proc = _run_hook_subprocess(script, payload)
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    self.assertEqual(proc.stdout.strip(), "", msg=f"unexpected deny output: {proc.stdout}")

                p95_ms = measure_p95_ms(invoke, runs=PRETOOL_RUNS)
                self.assertLessEqual(
                    p95_ms,
                    self.budget_ms,
                    msg=(
                        f"hooks/test_integrity_guard.py ({label}) cold-subprocess p95 {p95_ms:.1f}ms "
                        f"exceeded budget {self.budget_ms:.1f}ms (multiplier={self.multiplier})"
                    ),
                )

    def test_agy_test_integrity_guard_cold_subprocess_p95_within_budget(self) -> None:
        script = REPO_ROOT / "agy-plugin" / "hooks" / "agy_test_integrity_guard.py"
        cases: list[tuple[str, dict[str, object]]] = [
            (
                "non-test write_file",
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(REPO_ROOT),
                    "toolCall": {
                        "name": "write_file",
                        "args": {
                            "Path": "app/service.py",
                            "Content": "def compute(x: int) -> int:\n    return x + 1\n",
                        },
                    },
                },
            ),
            (
                "benign run_command",
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(REPO_ROOT),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "git status"},
                    },
                },
            ),
        ]

        for label, payload in cases:
            with self.subTest(case=label):
                def invoke() -> None:
                    proc = _run_hook_subprocess(script, payload, cwd=REPO_ROOT / "agy-plugin")
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    out = json.loads(proc.stdout)
                    self.assertEqual(out.get("decision"), "allow")

                p95_ms = measure_p95_ms(invoke, runs=PRETOOL_RUNS)
                self.assertLessEqual(
                    p95_ms,
                    self.budget_ms,
                    msg=(
                        f"agy-plugin/hooks/agy_test_integrity_guard.py ({label}) cold-subprocess p95 "
                        f"{p95_ms:.1f}ms exceeded budget {self.budget_ms:.1f}ms (multiplier={self.multiplier})"
                    ),
                )


class LintRepoLatencyBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.multiplier = perf_multiplier()
        self.budget_ms = LINT_REPO_BUDGET_MS * self.multiplier

    def test_lint_repo_full_repository_run_within_budget(self) -> None:
        script = REPO_ROOT / "tools" / "lint_repo.py"
        start = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-B", str(script), "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        self.assertEqual(proc.returncode, 0, msg=f"lint_repo failed: {proc.stdout}\n{proc.stderr}")
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"], msg=f"lint_repo reported issues: {report['issues']}")
        self.assertLessEqual(
            elapsed_ms,
            self.budget_ms,
            msg=(
                f"tools/lint_repo.py full repo run took {elapsed_ms:.1f}ms, "
                f"exceeding budget {self.budget_ms:.1f}ms (multiplier={self.multiplier})"
            ),
        )

    def test_lint_repo_in_isolated_temp_git_repo_within_budget(self) -> None:
        sample_files = {
            "tools/sample.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "hooks/sample.sh": "#!/usr/bin/env bash\nset -euo pipefail\necho ok\n",
            "config.json": '{"ok": true}\n',
        }
        with TempGitRepo(files=sample_files) as repo:
            start = time.perf_counter()
            report = lint_repo.run_lint(repo.path)
            elapsed_ms = (time.perf_counter() - start) * 1000.0

        self.assertTrue(report["ok"], msg=f"unexpected lint issues: {report['issues']}")
        self.assertLessEqual(
            elapsed_ms,
            self.budget_ms,
            msg=(
                f"lint_repo.run_lint(TempGitRepo) took {elapsed_ms:.1f}ms, "
                f"exceeding budget {self.budget_ms:.1f}ms (multiplier={self.multiplier})"
            ),
        )


class TelemetryTimeoutBoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self.multiplier = perf_multiplier()

    def test_slow_langfuse_endpoint_respects_caller_timeout_bound(self) -> None:
        server_delay_s = 2.0
        caller_timeout_s = 0.2
        max_elapsed_s = min(server_delay_s * 0.75, 0.75 * self.multiplier)

        with MockLangfuseServer(status_code=207, delay_s=server_delay_s) as srv:
            req = urllib.request.Request(
                f"{srv.base_url}/api/public/ingestion",
                data=b'{"batch": []}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            start = time.perf_counter()
            with self.assertRaises((TimeoutError, socket.timeout, urllib.error.URLError)):
                urllib.request.urlopen(req, timeout=caller_timeout_s)
            elapsed_s = time.perf_counter() - start

        self.assertLess(
            elapsed_s,
            max_elapsed_s,
            msg=(
                f"Slow endpoint request took {elapsed_s:.3f}s; expected bounded timeout "
                f"< {max_elapsed_s:.3f}s (server delay={server_delay_s}s)"
            ),
        )

    def test_unreachable_langfuse_endpoint_fails_fast(self) -> None:
        with MockLangfuseServer() as srv:
            closed_url = f"{srv.base_url}/api/public/ingestion"

        req = urllib.request.Request(
            closed_url,
            data=b'{"batch": []}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        start = time.perf_counter()
        with self.assertRaises(urllib.error.URLError):
            urllib.request.urlopen(req, timeout=1.0)
        elapsed_s = time.perf_counter() - start

        max_elapsed_s = 0.5 * self.multiplier
        self.assertLess(
            elapsed_s,
            max_elapsed_s,
            msg=(
                f"Unreachable endpoint took {elapsed_s:.3f}s; expected fast failure "
                f"< {max_elapsed_s:.3f}s"
            ),
        )


if __name__ == "__main__":
    unittest.main()
