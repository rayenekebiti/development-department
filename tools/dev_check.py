#!/usr/bin/env python3
"""Tiered fast local feedback and CI verification runner for development-department.

Zero third-party runtime dependencies (Python 3 stdlib only).

Modes:
- ``--fast`` (default): lint, contract, unit-fast (< 3.0s locally)
- ``--full``: lint, contract, unit, integration, perf, security (< 20s locally)
- ``--ci``: full stages with ``--strict-tools`` enabled
- ``--stage STAGE`` (repeatable): run specific stage(s)
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Any

STAGES: tuple[str, ...] = ("lint", "contract", "unit", "integration", "perf", "security")
FAST_STAGES: tuple[str, ...] = ("lint", "contract", "unit-fast")
ALL_STAGES: tuple[str, ...] = ("lint", "contract", "unit-fast", "unit", "integration", "perf", "security")

UNIT_EXCLUDED_TESTS: frozenset[str] = frozenset(
    {
        "test_repository_contract.py",
        "test_integration_e2e.py",
        "test_performance.py",
        "test_security.py",
    }
)

UNIT_FAST_FILES: tuple[str, ...] = (
    "tests/test_lint_repo.py",
    "tests/test_mocks.py",
    "tests/test_dev_check.py",
    "tests/test_task_state.py",
)


@dataclass(frozen=True)
class CommandRun:
    """Result of executing a single subprocess command."""

    command: list[str]
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class StageResult:
    """Aggregated result for a single verification stage."""

    name: str
    ok: bool
    returncode: int
    duration_ms: float
    commands: list[str]
    failures: tuple[CommandRun, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "returncode": self.returncode,
            "duration_ms": self.duration_ms,
            "commands": self.commands,
        }


def _discover_unit_tests(root: Path) -> list[str]:
    """Discover all ``tests/test_*.py`` files except non-unit stage tests."""
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    discovered = sorted(
        f"tests/{path.name}"
        for path in tests_dir.glob("test_*.py")
        if path.is_file() and path.name not in UNIT_EXCLUDED_TESTS
    )
    return discovered


def build_stage_commands(stage: str, root: Path, strict_tools: bool = False) -> list[list[str]]:
    """Return the list of command argv lists for ``stage``."""
    py = [sys.executable, "-B"]

    if stage == "lint":
        cmd = [*py, "tools/lint_repo.py"]
        if strict_tools:
            cmd.append("--strict-tools")
        return [cmd]

    if stage == "contract":
        return [[*py, "-m", "unittest", "tests/test_repository_contract.py"]]

    if stage == "unit-fast":
        return [
            [*py, "-m", "unittest", "discover", "-s", "improve"],
            [*py, "-m", "unittest", *UNIT_FAST_FILES],
        ]

    if stage == "unit":
        commands: list[list[str]] = []
        unit_files = _discover_unit_tests(root)
        if unit_files:
            commands.append([*py, "-m", "unittest", *unit_files])
        commands.extend(
            [
                [*py, "-m", "unittest", "discover", "-s", "improve"],
                [*py, "-m", "unittest", "discover", "-s", "optimize/tests", "-t", "."],
                [*py, "-m", "unittest", "discover", "-s", "observer/discovery/tests"],
            ]
        )
        return commands

    if stage == "integration":
        return [[*py, "-m", "unittest", "tests/test_integration_e2e.py"]]

    if stage == "perf":
        return [[*py, "-m", "unittest", "tests/test_performance.py"]]

    if stage == "security":
        return [[*py, "-m", "unittest", "tests/test_security.py"]]

    valid = ", ".join(ALL_STAGES)
    raise ValueError(f"Unknown stage {stage!r}; expected one of: {valid}")


def _exec_command(cmd: list[str], root: Path, env: dict[str, str]) -> CommandRun:
    proc = subprocess.run(
        cmd,
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return CommandRun(
        command=cmd,
        returncode=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
    )


def _run_stage(
    stage: str,
    root: Path,
    env: dict[str, str],
    strict_tools: bool,
    fail_fast: bool,
) -> StageResult:
    commands = build_stage_commands(stage, root, strict_tools=strict_tools)
    start = time.perf_counter()
    runs: list[CommandRun] = []

    if fail_fast or len(commands) <= 1:
        for cmd in commands:
            run = _exec_command(cmd, root, env)
            runs.append(run)
            if fail_fast and run.returncode != 0:
                break
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(commands))) as pool:
            futures = [pool.submit(_exec_command, cmd, root, env) for cmd in commands]
            for fut in futures:
                runs.append(fut.result())

    duration_ms = round((time.perf_counter() - start) * 1000, 2)
    failures = tuple(r for r in runs if r.returncode != 0)
    returncode = failures[0].returncode if failures else 0
    return StageResult(
        name=stage,
        ok=not failures,
        returncode=returncode,
        duration_ms=duration_ms,
        commands=[shlex.join(r.command) for r in runs],
        failures=failures,
    )


def _infer_mode(stages: list[str], strict_tools: bool) -> str:
    stage_tuple = tuple(stages)
    if stage_tuple == FAST_STAGES:
        return "fast"
    if stage_tuple == STAGES:
        return "ci" if strict_tools else "full"
    return "stage"


def _format_duration(duration_ms: float) -> str:
    if duration_ms >= 1000.0:
        return f"{duration_ms / 1000.0:.2f}s"
    return f"{duration_ms:.0f}ms"


def _print_human_summary(mode: str, results: list[StageResult], total_duration_ms: float, ok: bool) -> None:
    print(f"dev_check ({mode})")
    print(f"{'STAGE':<14} {'STATUS':<8} {'DURATION':>10}")
    print("-" * 34)
    for res in results:
        status = "PASS" if res.ok else f"FAIL({res.returncode})"
        print(f"{res.name:<14} {status:<8} {_format_duration(res.duration_ms):>10}")
    print("-" * 34)
    overall = "PASS" if ok else "FAIL"
    print(f"{'Total':<14} {overall:<8} {_format_duration(total_duration_ms):>10}")

    for res in results:
        for failure in res.failures:
            print(f"\n--- [{res.name}] FAILED (exit {failure.returncode}): {shlex.join(failure.command)} ---")
            if failure.stdout.strip():
                print(failure.stdout.rstrip())
            if failure.stderr.strip():
                print(failure.stderr.rstrip())


def run_stages(
    stages: list[str],
    strict_tools: bool = False,
    fail_fast: bool = False,
    json_output: bool = False,
    root: Path | None = None,
    *,
    mode: str | None = None,
) -> int:
    """Execute ``stages`` in order, emit human or JSON output, and return exit code."""
    for stage in stages:
        if stage not in ALL_STAGES:
            valid = ", ".join(ALL_STAGES)
            raise ValueError(f"Unknown stage {stage!r}; expected one of: {valid}")

    repo_root = (root if root is not None else Path(__file__).resolve().parents[1]).resolve()
    effective_mode = mode if mode is not None else _infer_mode(stages, strict_tools)

    child_env = dict(os.environ)
    child_env["DD_DEV_CHECK_ACTIVE"] = "1"

    total_start = time.perf_counter()
    results: list[StageResult] = []

    for stage in stages:
        res = _run_stage(stage, repo_root, child_env, strict_tools=strict_tools, fail_fast=fail_fast)
        results.append(res)
        if fail_fast and not res.ok:
            break

    total_duration_ms = round((time.perf_counter() - total_start) * 1000, 2)
    ok = all(r.ok for r in results)

    if json_output:
        payload = {
            "ok": ok,
            "mode": effective_mode,
            "total_duration_ms": total_duration_ms,
            "stages": [r.to_dict() for r in results],
        }
        print(json.dumps(payload, indent=2))
    else:
        _print_human_summary(effective_mode, results, total_duration_ms, ok)

    return 0 if ok else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for ``dev_check.py``."""
    parser = argparse.ArgumentParser(
        description="Tiered fast local feedback and CI verification runner.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--fast",
        action="store_true",
        help="Run fast local feedback stages: lint, contract, unit-fast (default).",
    )
    mode_group.add_argument(
        "--full",
        action="store_true",
        help="Run all verification stages: lint, contract, unit, integration, perf, security.",
    )
    mode_group.add_argument(
        "--ci",
        action="store_true",
        help="Run all verification stages with --strict-tools enabled.",
    )
    mode_group.add_argument(
        "--stage",
        action="append",
        dest="stages",
        choices=ALL_STAGES,
        metavar="STAGE",
        help=f"Run specific stage(s) (repeatable). Choices: {', '.join(ALL_STAGES)}.",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop immediately after the first failing stage.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--strict-tools",
        action="store_true",
        help="Pass --strict-tools to tools/lint_repo.py.",
    )
    return parser.parse_args(argv)


def resolve_selection(args: argparse.Namespace) -> tuple[list[str], str, bool]:
    """Resolve CLI arguments to ``(stages, mode, strict_tools)``."""
    if args.stages:
        return list(args.stages), "stage", bool(args.strict_tools)
    if args.ci:
        return list(STAGES), "ci", True
    if args.full:
        return list(STAGES), "full", bool(args.strict_tools)
    return list(FAST_STAGES), "fast", bool(args.strict_tools)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    stages, mode, strict_tools = resolve_selection(args)
    return run_stages(
        stages,
        strict_tools=strict_tools,
        fail_fast=args.fail_fast,
        json_output=args.json_output,
        mode=mode,
    )


if __name__ == "__main__":
    sys.exit(main())
