#!/usr/bin/env python3
"""Tracks Antigravity subagent conversationId -> agent TypeName mapping.

Because Antigravity hook payloads do not include the subagent's TypeName,
this module records pending invoke_subagent calls (keyed by rootConversationId)
and resolves each child conversationId by matching its initial SYSTEM_MESSAGE
prompt in transcriptPath against the recorded pending invocations.
"""
import contextlib
import fcntl
import json
import os
import re
import tempfile
import time

MAX_AGE_SECONDS = 24 * 3600


def state_dir():
    return os.path.abspath(os.path.expanduser(os.environ.get(
        "AGY_ROLE_STATE_DIR", "~/.gemini/hooks-state/development-department-roles")))


def state_path(root_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", root_id or "default")
    return os.path.join(state_dir(), safe + ".json")


@contextlib.contextmanager
def locked(root_id):
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    with open(state_path(root_id) + ".lock", "a+", encoding="utf-8") as lock:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _load(root_id):
    try:
        with open(state_path(root_id), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("pending", [])
            data.setdefault("roles", {})
            data.setdefault("bases", {})
            return data
    except (OSError, ValueError):
        pass
    return {"pending": [], "roles": {}, "bases": {}}


def _save(root_id, data):
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=state_dir())
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.chmod(tmp, 0o600)
            json.dump(data, f)
        os.replace(tmp, state_path(root_id))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _resolve_head_sha(cwd):
    if not cwd or not isinstance(cwd, str) or "\x00" in cwd:
        return ""
    try:
        if not os.path.isdir(cwd):
            return ""
    except (OSError, ValueError):
        return ""
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return ""


def record_invoke(root_id, type_name, prompt, base_sha="", cwd=""):
    if not root_id or not type_name:
        return
    resolved_sha = (base_sha or "").strip() if isinstance(base_sha, str) else ""
    if not resolved_sha and cwd:
        resolved_sha = _resolve_head_sha(cwd)
    now = time.time()
    type_str = str(type_name)
    prompt_snippet = (prompt or "")[:500]
    with locked(root_id):
        data = _load(root_id)
        data["pending"] = [
            p for p in data["pending"] if now - p.get("ts", 0) < MAX_AGE_SECONDS
        ][-50:]
        # Merge when agy_readonly_guard (without base_sha/cwd) and agy_test_integrity_guard
        # (with base_sha/cwd) both fire on the same invoke_subagent tool call.
        for item in reversed(data["pending"]):
            if (
                item.get("type_name") == type_str
                and item.get("prompt") == prompt_snippet
                and abs(now - item.get("ts", 0)) < 5.0
            ):
                if resolved_sha and not item.get("base_sha"):
                    item["base_sha"] = resolved_sha
                    _save(root_id, data)
                    return
                if item.get("base_sha") and not base_sha and not cwd:
                    return
        entry = {
            "type_name": type_str,
            "prompt": prompt_snippet,
            "ts": now,
        }
        if resolved_sha:
            entry["base_sha"] = resolved_sha
        data["pending"].append(entry)
        _save(root_id, data)


def _first_system_prompt(transcript_path):
    if not transcript_path or not os.path.isfile(transcript_path):
        return ""
    try:
        with open(transcript_path, encoding="utf-8") as f:
            for _ in range(10):
                line = f.readline()
                if not line:
                    break
                entry = json.loads(line)
                if entry.get("type") == "SYSTEM_MESSAGE":
                    return entry.get("content") or ""
    except (OSError, ValueError):
        pass
    return ""


def _resolve_pending_locked(data, event):
    conv = (event or {}).get("conversationId") or ""
    pending = data.get("pending") or []
    if not pending:
        return None
    sys_msg = _first_system_prompt(event.get("transcriptPath", ""))
    matched_idx = None
    if sys_msg:
        for idx, item in enumerate(pending):
            snippet = (item.get("prompt") or "")[:120].strip()
            if snippet and snippet in sys_msg:
                matched_idx = idx
                break
    if matched_idx is None and len(pending) == 1:
        matched_idx = 0
    if matched_idx is None:
        return None
    chosen = pending.pop(matched_idx)
    role = chosen["type_name"]
    data["roles"][conv] = role
    if chosen.get("base_sha"):
        data.setdefault("bases", {})[conv] = chosen["base_sha"]
    return role


def resolve_role(event):
    """Return the subagent TypeName for event, or None if main agent / unknown."""
    conv = (event or {}).get("conversationId") or ""
    root = (event or {}).get("rootConversationId") or ""
    if not conv or not root or conv == root:
        return None
    with locked(root):
        data = _load(root)
        if conv in data["roles"]:
            return data["roles"][conv]
        role = _resolve_pending_locked(data, event)
        if role is not None:
            _save(root, data)
        return role


def resolve_base_sha(event):
    """Return the captured starting HEAD SHA for the subagent, or None."""
    conv = (event or {}).get("conversationId") or ""
    root = (event or {}).get("rootConversationId") or ""
    if not conv or not root or conv == root:
        return None
    with locked(root):
        data = _load(root)
        bases = data.get("bases") or {}
        if conv in bases:
            return bases[conv] or None
        if conv not in data.get("roles", {}):
            role = _resolve_pending_locked(data, event)
            if role is not None:
                _save(root, data)
                return (data.get("bases") or {}).get(conv) or None
        return None
