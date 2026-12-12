#!/usr/bin/env python3
"""Standalone CLI and operator override tool for test-integrity enforcement.

Stdlib-only Python 3.10+ script compatible with ``python3 -B -I``.
Imports ``hooks/test_integrity.py`` across repository and installed layouts.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shlex
import sys
from typing import Any

AGENT_ENV_MARKERS: tuple[str, ...] = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "ANTIGRAVITY_AGENT",
    "AGY_AGENT",
    "AGY_CONVERSATION_ID",
)


def _load_core() -> Any:
    """Locate and import ``hooks/test_integrity.py`` across repo and installed layouts."""
    here = os.path.dirname(os.path.abspath(__file__))
    real_here = os.path.dirname(os.path.realpath(__file__))
    raw_candidates = [
        os.path.abspath(os.path.join(here, "..", "hooks")),
        os.path.abspath(os.path.join(real_here, "..", "hooks")),
        os.path.abspath(os.path.join(here, "..", "..", "hooks")),
        os.path.abspath(os.path.join(real_here, "..", "..", "hooks")),
        os.path.abspath(os.path.join(here, "..", "..", "hooks", "team")),
        os.path.abspath(os.path.join(real_here, "..", "..", "hooks", "team")),
        os.path.abspath(os.path.expanduser("~/.claude/hooks/team")),
        os.path.abspath(os.path.expanduser("~/.claude/hooks")),
        os.path.abspath(os.path.expanduser("~/.gemini/config/plugins/development-department/hooks")),
    ]
    seen: set[str] = set()
    candidates: list[str] = []
    for cand in raw_candidates:
        if cand not in seen:
            seen.add(cand)
            candidates.append(cand)

    for cand in candidates:
        core_file = os.path.join(cand, "test_integrity.py")
        if not os.path.isfile(core_file):
            continue
        existing = sys.modules.get("test_integrity")
        if existing is not None and os.path.realpath(getattr(existing, "__file__", "")) == os.path.realpath(core_file):
            return existing
        if "test_integrity" not in sys.modules:
            if cand not in sys.path:
                sys.path.insert(0, cand)
            import test_integrity as core

            return core
        spec = importlib.util.spec_from_file_location("_dd_test_integrity_core", core_file)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

    raise ImportError("Unable to locate hooks/test_integrity.py")


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _emit_error(message: str, *, as_json: bool = False, extra: dict[str, Any] | None = None) -> None:
    if as_json:
        payload: dict[str, Any] = {"ok": False, "error": message}
        if extra:
            payload.update(extra)
        _emit_json(payload)
    else:
        print(f"ERROR: {message}", file=sys.stderr)


def _cmd_check(core: Any, args: argparse.Namespace) -> int:
    result = core.check_diff(args.project, base_sha=args.base)
    if args.json:
        _emit_json(result)

    if result.get("error"):
        if not args.json:
            print(f"ERROR: {result['error']}", file=sys.stderr)
        return 2

    blocking = result.get("blocking_findings") or []
    overridden = result.get("overridden_findings") or []
    overrides = result.get("active_overrides") or []

    if blocking:
        if not args.json:
            for finding in blocking:
                loc = f"{finding.get('file') or '<repo>'}:{finding.get('line', 0)}"
                print(f"{loc}: [{finding.get('rule')}] {finding.get('message')}")
            base_short = str(result.get("base_sha") or "")[:12]
            print(
                f"FAIL: {len(blocking)} blocking finding(s) "
                f"(base {base_short}, {len(overrides)} active override(s))."
            )
        return 1

    if not args.json:
        base_short = str(result.get("base_sha") or "")[:12]
        overridden_note = f", {len(overridden)} overridden" if overridden else ""
        print(f"OK: test integrity clean (base {base_short}, {len(overrides)} active override(s){overridden_note}).")
    return 0


def _cmd_inspect_command(core: Any, args: argparse.Namespace) -> int:
    command = args.command[1:] if args.command[:1] == ["--"] else list(args.command)
    project_abs = os.path.abspath(os.path.expanduser(args.project or "."))

    if not os.path.isdir(project_abs):
        _emit_error(
            f"project directory does not exist: {project_abs}",
            as_json=args.json,
            extra={"command": command, "project": project_abs},
        )
        return 2

    if not command:
        _emit_error(
            "inspect-command requires a command after '--'",
            as_json=args.json,
            extra={"command": [], "project": project_abs},
        )
        return 2

    intent_reason = core.check_command_intent(shlex.join(command), project_abs)
    res = core.validate_test_command(command, project_abs)

    if intent_reason is not None:
        payload = {
            "ok": False,
            "reason": intent_reason,
            "runner": res.get("runner", "blocked"),
            "scoped": bool(res.get("scoped", False)),
            "has_tests": bool(res.get("has_tests", core.has_test_files(project_abs))),
            "command": command,
            "project": project_abs,
        }
    else:
        payload = {**res, "command": command, "project": project_abs}

    if args.json:
        _emit_json(payload)
    elif payload["ok"]:
        scope_note = " (scoped)" if payload.get("scoped") else ""
        print(f"ALLOWED{scope_note}: runner={payload.get('runner')} has_tests={payload.get('has_tests')}")
    else:
        print(f"REJECTED: {payload.get('reason')} (runner={payload.get('runner')})")

    return 0 if payload["ok"] else 1


def _cmd_status(core: Any, args: argparse.Namespace) -> int:
    diff_res = core.check_diff(args.project, base_sha=args.base)
    if diff_res.get("error"):
        _emit_error(
            str(diff_res["error"]),
            as_json=args.json,
            extra={
                "root": diff_res.get("root"),
                "base_sha": diff_res.get("base_sha"),
                "override_dir": core.override_dir(),
                "active_overrides": [],
            },
        )
        return 2

    git_root = diff_res["root"]
    pid = core._project_id(git_root)
    overrides = diff_res["active_overrides"]
    blocking = diff_res["blocking_findings"]
    overridden = diff_res["overridden_findings"]
    summary = {
        "clean": bool(diff_res["ok"]),
        "has_test_files": core.has_test_files(git_root),
        "total_findings": len(diff_res["findings"]),
        "blocking_count": len(blocking),
        "overridden_count": len(overridden),
        "active_override_count": len(overrides),
    }
    payload = {
        "ok": diff_res["ok"],
        "root": git_root,
        "project_id": pid,
        "base_sha": diff_res["base_sha"],
        "override_dir": core.override_dir(),
        "active_overrides": overrides,
        "summary": summary,
        "blocking_findings": blocking,
        "overridden_findings": overridden,
        "error": None,
    }

    if args.json:
        _emit_json(payload)
        return 0

    print(f"Project root: {git_root} (id: {pid})")
    print(f"Resolved base: {diff_res['base_sha']}")
    print(f"Override dir: {core.override_dir()}")
    print(f"Active overrides: {len(overrides)}")
    for ov in overrides:
        files_str = ",".join(ov.get("files", []))
        print(f"  - {ov['id']} files={files_str} expires={ov.get('expires_at')} reason={ov.get('reason')}")
    state_label = "clean" if summary["clean"] else f"{len(blocking)} blocking finding(s)"
    print(
        f"Integrity summary: {state_label} "
        f"({len(overridden)} overridden, has_test_files={summary['has_test_files']})"
    )
    for finding in blocking:
        loc = f"{finding.get('file') or '<repo>'}:{finding.get('line', 0)}"
        print(f"  - {loc}: [{finding.get('rule')}] {finding.get('message')}")
    return 0


def _cmd_grant_override(core: Any, args: argparse.Namespace) -> int:
    active_markers = [marker for marker in AGENT_ENV_MARKERS if os.environ.get(marker, "").strip()]
    if active_markers:
        _emit_error(
            f"grant-override cannot run inside an agent session (detected {', '.join(active_markers)}); "
            "run directly from an interactive operator terminal",
            as_json=args.json,
        )
        return 2

    if not sys.stdin.isatty():
        _emit_error(
            "grant-override requires an interactive TTY (sys.stdin.isatty() is False); "
            "piped or non-interactive execution is not allowed",
            as_json=args.json,
        )
        return 2

    files = [item.strip() for item in args.files.split(",") if item.strip()]
    try:
        record = core.grant_override(
            args.project,
            files,
            args.reason,
            base_sha=args.base,
            plan_path=args.plan,
            ttl_hours=args.ttl_hours,
        )
    except core.TestIntegrityError as exc:
        _emit_error(str(exc), as_json=args.json)
        return 2

    if args.json:
        _emit_json({"ok": True, "override": record})
    else:
        print(
            f"Override granted: {record['id']} "
            f"(base={record['base_sha'][:12]}, files={','.join(record['files'])}, expires={record['expires_at']})"
        )
    return 0


def _cmd_revoke_override(core: Any, args: argparse.Namespace) -> int:
    try:
        count = core.revoke_override(args.project, override_id=args.id, all_overrides=args.all)
    except core.TestIntegrityError as exc:
        _emit_error(str(exc), as_json=args.json)
        return 2

    if args.json:
        _emit_json({"ok": True, "revoked": count})
    else:
        print(f"Revoked {count} override(s).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for ``tools/test_integrity.py``."""
    parser = argparse.ArgumentParser(description="Test-integrity diff checker and operator override tool")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="check git diff against base SHA for weakened tests")
    p_check.add_argument("--project", default=".", help="project or worktree path (default: .)")
    p_check.add_argument("--base", default=None, help="base commit SHA/ref (default: DD_TEST_INTEGRITY_BASE or HEAD)")
    p_check.add_argument("--json", action="store_true", help="emit JSON output")

    p_inspect = sub.add_parser("inspect-command", help="validate whether a test command is unfiltered and non-trivial")
    p_inspect.add_argument("--project", default=".", help="project path (default: .)")
    p_inspect.add_argument("--json", action="store_true", help="emit JSON output")
    p_inspect.add_argument("command", nargs=argparse.REMAINDER, help="command after '--'")

    p_status = sub.add_parser("status", help="show active overrides, resolved base, and integrity summary")
    p_status.add_argument("--project", default=".", help="project or worktree path (default: .)")
    p_status.add_argument("--base", default=None, help="base commit SHA/ref")
    p_status.add_argument("--json", action="store_true", help="emit JSON output")

    p_grant = sub.add_parser("grant-override", help="grant a scoped operator override (interactive TTY only)")
    p_grant.add_argument("--project", default=".", help="project or worktree path (default: .)")
    p_grant.add_argument("--files", required=True, help="comma-separated list of test/config files")
    p_grant.add_argument("--reason", required=True, help="justification for intentional test/spec change")
    p_grant.add_argument("--base", default=None, help="base commit SHA/ref")
    p_grant.add_argument("--plan", default="", help="optional plan path authorizing the change")
    p_grant.add_argument("--ttl-hours", type=int, default=24, help="override lifetime in hours (default: 24)")
    p_grant.add_argument("--json", action="store_true", help="emit JSON output")

    p_revoke = sub.add_parser("revoke-override", help="revoke one or all overrides for a project")
    p_revoke.add_argument("--project", default=".", help="project or worktree path (default: .)")
    scope = p_revoke.add_mutually_exclusive_group(required=True)
    scope.add_argument("--id", default=None, help="override ID (32-char hex) to revoke")
    scope.add_argument("--all", action="store_true", help="revoke all active overrides for the project")
    p_revoke.add_argument("--json", action="store_true", help="emit JSON output")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning an integer exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    core = _load_core()

    if args.cmd == "check":
        return _cmd_check(core, args)
    if args.cmd == "inspect-command":
        return _cmd_inspect_command(core, args)
    if args.cmd == "status":
        return _cmd_status(core, args)
    if args.cmd == "grant-override":
        return _cmd_grant_override(core, args)
    if args.cmd == "revoke-override":
        return _cmd_revoke_override(core, args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
