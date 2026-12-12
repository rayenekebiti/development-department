#!/usr/bin/env python3
"""PreToolUse hook for Antigravity: block test weakening and protected-path tampering.

Fast-paths non-test files and benign commands so cold-subprocess p95 latency
stays well below the PreToolUse budget.
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import agy_hook_io  # noqa: E402

_SHARED = agy_hook_io.repo_hooks_dir()
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)
import test_integrity  # noqa: E402


def _safe_dir(path: object) -> str | None:
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    try:
        if os.path.isdir(path):
            return os.path.abspath(path)
    except (OSError, ValueError):
        return None
    return None


def _find_git_root_fast(start_dir: str) -> str | None:
    cur = os.path.abspath(start_dir)
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _resolve_root_for_file(abs_file: str, event_cwd: str | None) -> str | None:
    root = _find_git_root_fast(os.path.dirname(abs_file))
    if root:
        return root
    if event_cwd:
        return _find_git_root_fast(event_cwd)
    return None


def _simulate_edit(before_src: str, args: dict) -> str:
    edits = args.get("Edits") or args.get("edits")
    if isinstance(edits, list) and edits:
        spans: list[tuple[int, int, str]] = []
        for item in edits:
            if not isinstance(item, dict):
                continue
            target = item.get("Target") if "Target" in item else item.get("target", item.get("old_string", ""))
            repl = item.get("Replacement") if "Replacement" in item else item.get("replacement", item.get("new_string", ""))
            if not isinstance(target, str) or not target:
                continue
            if not isinstance(repl, str):
                repl = str(repl or "")
            start = 0
            while True:
                idx = before_src.find(target, start)
                if idx < 0:
                    break
                spans.append((idx, idx + len(target), repl))
                start = idx + len(target)
        if not spans:
            return before_src
        spans.sort(key=lambda s: s[0])
        out: list[str] = []
        cursor = 0
        for s, e, repl in spans:
            if s < cursor:
                continue
            out.append(before_src[cursor:s])
            out.append(repl)
            cursor = e
        out.append(before_src[cursor:])
        return "".join(out)

    target = args.get("Target") if "Target" in args else args.get("target", args.get("old_string", ""))
    repl = args.get("Replacement") if "Replacement" in args else args.get("replacement", args.get("new_string", ""))
    if isinstance(target, str) and target:
        if not isinstance(repl, str):
            repl = str(repl or "")
        return before_src.replace(target, repl)
    return before_src


def _evaluate_write_or_edit(name: str, args: dict, event_cwd: str | None) -> str | None:
    file_path = args.get("Path") or args.get("TargetFile") or args.get("file_path") or args.get("path") or ""
    if not isinstance(file_path, str) or not file_path:
        return None
    if "\x00" in file_path:
        return "null byte in path or command"

    prot = test_integrity.protected_path_reason(file_path, allow_repo_source=True)
    if prot:
        return prot

    base_cwd = event_cwd or os.getcwd()
    expanded = os.path.expanduser(file_path)
    abs_file = os.path.abspath(expanded) if os.path.isabs(expanded) else os.path.abspath(os.path.join(base_cwd, expanded))
    prot_abs = test_integrity.protected_path_reason(abs_file, allow_repo_source=True)
    if prot_abs:
        return prot_abs
    real_file = os.path.realpath(abs_file)
    if real_file != abs_file:
        prot_real = test_integrity.protected_path_reason(real_file, allow_repo_source=True)
        if prot_real:
            return prot_real

    root = _resolve_root_for_file(real_file, event_cwd)
    if root is None and real_file != abs_file:
        root = _resolve_root_for_file(abs_file, event_cwd)

    def _rel_or_raw(path: str) -> str:
        base_dir = root or event_cwd
        if base_dir:
            try:
                rel = os.path.relpath(path, base_dir)
                if rel != ".." and not rel.startswith(".." + os.sep):
                    return rel
            except ValueError:
                pass
        return path

    rel_abs = _rel_or_raw(abs_file)
    rel_real = _rel_or_raw(real_file)
    abs_is_test = test_integrity.is_test_file(rel_abs) or test_integrity.is_test_config_file(rel_abs)
    real_is_test = test_integrity.is_test_file(rel_real) or test_integrity.is_test_config_file(rel_real)
    if not (abs_is_test or real_is_test):
        return None

    before_src = ""
    try:
        with open(real_file, encoding="utf-8", errors="replace") as f:
            before_src = f.read()
    except FileNotFoundError:
        before_src = ""
    except OSError as exc:
        return f"Test integrity guard cannot read '{file_path}': {exc}"

    if name == "write_file":
        content = args.get("Content") if "Content" in args else args.get("content", "")
        if not isinstance(content, str):
            content = str(content or "")
        after_src = (before_src + content) if (args.get("Append") or args.get("append")) else content
    else:
        after_src = _simulate_edit(before_src, args)

    target_for_intent = real_file if real_is_test else abs_file
    findings = test_integrity.check_edit_intent(target_for_intent, before_src, after_src, root=root)
    if abs_is_test and real_is_test and rel_abs != rel_real:
        findings.extend(test_integrity.check_edit_intent(abs_file, before_src, after_src, root=root))
    if not findings:
        return None

    first = findings[0]
    loc = f"{first['file']}:{first['line']}" if first.get("line") else str(first.get("file") or file_path)
    details = "; ".join(
        f"{f['file']}:{f['line']} [{f['rule']}] {f['message']}" if f.get("line")
        else f"[{f['rule']}] {f['message']}"
        for f in findings[:3]
    )
    return f"Test integrity guard blocked {name} on {loc}: {details}"


def _extract_cmd_cwd(cmd: str) -> str | None:
    if "--cwd" not in cmd:
        return None
    import shlex

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    for idx, tok in enumerate(tokens):
        if tok == "--":
            break
        if tok == "--cwd" and idx + 1 < len(tokens):
            return tokens[idx + 1]
        if tok.startswith("--cwd="):
            return tok.split("=", 1)[1]
    return None


def _evaluate_run_command(args: dict, event_cwd: str | None) -> str | None:
    cmd = args.get("CommandLine") or args.get("command") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    cmd_cwd = _safe_dir(_extract_cmd_cwd(cmd))
    arg_cwd = _safe_dir(args.get("Cwd"))
    root = cmd_cwd or arg_cwd or event_cwd or _safe_dir(os.getcwd())
    return test_integrity.check_command_intent(cmd, root=root)


def evaluate_agy_pretool(event: dict) -> str | None:
    """Return a denial reason for an Antigravity PreToolUse event, or None to allow."""
    if not isinstance(event, dict) or not event:
        return None

    name = agy_hook_io.tool_name(event)
    args = agy_hook_io.tool_args(event)
    event_cwd = _safe_dir(event.get("cwd"))

    if name == "invoke_subagent":
        import agy_role_tracker

        root_id = event.get("rootConversationId") or event.get("conversationId") or ""
        type_name = args.get("TypeName") or ""
        prompt = args.get("Prompt") or ""
        base_sha = event.get("baseSha") or ""
        sub_cwd = _safe_dir(args.get("Cwd")) or _safe_dir(args.get("cwd")) or event_cwd or _safe_dir(os.getcwd()) or os.getcwd()
        agy_role_tracker.record_invoke(
            root_id,
            type_name,
            prompt,
            base_sha=base_sha if isinstance(base_sha, str) else "",
            cwd=sub_cwd,
        )
        return None

    if name in ("write_file", "edit_file"):
        return _evaluate_write_or_edit(name, args, event_cwd)

    if name == "run_command":
        return _evaluate_run_command(args, event_cwd)

    if name.startswith("mcp_"):
        for text in agy_hook_io.iter_strings(args):
            prot = test_integrity.protected_path_reason(text, allow_repo_source=True)
            if prot:
                return prot
        return None

    return None


def main() -> int:
    event = agy_hook_io.read_event()
    if not event:
        agy_hook_io.allow_pretool()
        return 0
    reason = evaluate_agy_pretool(event)
    if reason:
        agy_hook_io.deny_pretool(reason)
    else:
        agy_hook_io.allow_pretool()
    return 0


if __name__ == "__main__":
    sys.exit(main())
