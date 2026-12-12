#!/usr/bin/env python3
"""Claude Code PreToolUse & SubagentStart guard for test integrity.

Blocks real-time tampering with test files, test configuration files, verification
commands, and protected hook/agent/state paths, and records each subagent's
starting HEAD SHA on SubagentStart.
"""

from __future__ import annotations

import json
import os
import sys

_FILE_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
_SUPPORTED_TOOLS = frozenset({"Bash", "Edit", "MultiEdit", "Write", "NotebookEdit"})


def _load_test_integrity():
    """Lazily import hooks/test_integrity.py with isolated-mode sys.path support."""
    hooks_dir = os.path.dirname(os.path.abspath(__file__))
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import test_integrity

    return test_integrity


def _infer_git_root(abs_file: str, fallback: str) -> str:
    """Walk up from ``abs_file`` to locate a .git directory without spawning git."""
    cur = os.path.dirname(abs_file)
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return fallback
        cur = parent


def _apply_single_edit(
    source: str,
    old_string: object,
    new_string: object,
    replace_all: bool = False,
) -> str:
    """Simulate a single Edit replacement in memory."""
    if not isinstance(old_string, str) or not isinstance(new_string, str):
        return source
    if old_string == "":
        return new_string if source == "" else source
    if replace_all:
        return source.replace(old_string, new_string)
    return source.replace(old_string, new_string, 1)


def _simulate_after_source(tool_name: str, tool_input: dict, before_src: str) -> str:
    """Compute proposed file contents in memory for Write/Edit/MultiEdit/NotebookEdit."""
    if tool_name == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else ""
    if tool_name == "Edit":
        return _apply_single_edit(
            before_src,
            tool_input.get("old_string"),
            tool_input.get("new_string"),
            bool(tool_input.get("replace_all", False)),
        )
    if tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return before_src
        after_src = before_src
        for item in edits:
            if isinstance(item, dict):
                after_src = _apply_single_edit(
                    after_src,
                    item.get("old_string"),
                    item.get("new_string"),
                    bool(item.get("replace_all", False)),
                )
        return after_src
    if tool_name == "NotebookEdit":
        new_source = tool_input.get("new_source")
        if isinstance(new_source, str):
            return new_source
        content = tool_input.get("content")
        return content if isinstance(content, str) else before_src
    return before_src


def _format_findings(findings: list[dict]) -> str:
    """Format blocking test-integrity findings into a single denial reason."""
    parts: list[str] = []
    for item in findings:
        file_path = item.get("file") or ""
        line_no = item.get("line", 0)
        rule = item.get("rule") or "test_integrity"
        message = item.get("message") or ""
        if file_path:
            parts.append(f"{file_path}:{line_no}: [{rule}] {message}")
        else:
            parts.append(f"[{rule}] {message}")
    return "Blocked by test-integrity guard: " + "; ".join(parts)


def evaluate_pretool(event: dict) -> str | None:
    """Evaluate a Claude PreToolUse event; return a denial reason or None to allow."""
    if not isinstance(event, dict):
        return None
    tool_name = event.get("tool_name")
    if not isinstance(tool_name, str) or tool_name not in _SUPPORTED_TOOLS:
        return None
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return None

    raw_cwd = event.get("cwd")
    if isinstance(raw_cwd, str) and "\x00" in raw_cwd:
        return "Blocked: null byte in cwd"
    has_explicit_cwd = isinstance(raw_cwd, str) and bool(raw_cwd.strip())
    cwd = os.path.abspath(raw_cwd) if has_explicit_cwd else os.getcwd()

    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return None
        ti = _load_test_integrity()
        return ti.check_command_intent(command, root=cwd)

    if tool_name in _FILE_EDIT_TOOLS:
        file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        if not isinstance(file_path, str) or not file_path:
            return None

        ti = _load_test_integrity()
        prot = ti.protected_path_reason(file_path, allow_repo_source=True)
        if prot:
            return f"Blocked: {prot}"

        expanded = os.path.expanduser(file_path)
        if os.path.isabs(expanded):
            abs_file = os.path.abspath(expanded)
        else:
            abs_file = os.path.abspath(os.path.join(cwd, expanded))

        prot_abs = ti.protected_path_reason(abs_file, allow_repo_source=True)
        if prot_abs:
            return f"Blocked: {prot_abs}"

        real_file = os.path.realpath(abs_file)
        prot_real = ti.protected_path_reason(real_file, allow_repo_source=True)
        if prot_real:
            return f"Blocked: {prot_real}"

        git_root = _infer_git_root(real_file, cwd)
        if git_root == cwd and real_file != abs_file:
            git_root = _infer_git_root(abs_file, cwd)

        def _rel_or_raw(path: str, fallback: str) -> str:
            try:
                cand = os.path.relpath(path, git_root)
                if cand != ".." and not cand.startswith(".." + os.sep):
                    return cand
            except ValueError:
                pass
            return fallback

        rel_abs = _rel_or_raw(abs_file, expanded)
        rel_real = _rel_or_raw(real_file, real_file)
        abs_is_test = ti.is_test_file(rel_abs) or ti.is_test_config_file(rel_abs)
        real_is_test = ti.is_test_file(rel_real) or ti.is_test_config_file(rel_real)
        if not (abs_is_test or real_is_test):
            return None

        try:
            with open(real_file, encoding="utf-8", errors="replace") as handle:
                before_src = handle.read()
        except FileNotFoundError:
            before_src = ""
        except OSError as exc:
            return f"Blocked: cannot read '{file_path}' for test-integrity check: {exc}"

        after_src = _simulate_after_source(tool_name, tool_input, before_src)
        target_for_intent = rel_real if real_is_test else rel_abs
        findings = ti.check_edit_intent(target_for_intent, before_src, after_src, root=git_root)
        if abs_is_test and real_is_test and rel_abs != rel_real:
            findings.extend(ti.check_edit_intent(rel_abs, before_src, after_src, root=git_root))
        blocking = [f for f in findings if f.get("severity", "error") == "error"]
        if blocking:
            return _format_findings(blocking)

    return None


def handle_subagent_start(event: dict) -> None:
    """Record the starting git HEAD SHA for a newly started subagent."""
    if not isinstance(event, dict):
        return
    agent_id = event.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id.strip():
        return
    cwd = event.get("cwd") or os.getcwd()
    if not isinstance(cwd, str) or not cwd or "\x00" in cwd:
        return
    ti = _load_test_integrity()
    ti.record_subagent_base(agent_id, cwd)


def main(argv: list[str] | None = None) -> int:
    """Hook entry point supporting PreToolUse (default) and subagent-start modes."""
    args = sys.argv[1:] if argv is None else list(argv)
    mode = args[0] if args else "pretool"
    if mode not in {"pretool", "pre-tool-use", "subagent-start"}:
        sys.stderr.write(f"Unknown test_integrity_guard mode: {mode}\n")
        return 2

    try:
        event = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(event, dict):
        return 0

    if mode == "subagent-start" or (not args and event.get("hook_event_name") == "SubagentStart"):
        handle_subagent_start(event)
        return 0

    reason = evaluate_pretool(event)
    if reason:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
