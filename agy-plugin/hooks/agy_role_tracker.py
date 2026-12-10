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
            return data
    except (OSError, ValueError):
        pass
    return {"pending": [], "roles": {}}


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


def record_invoke(root_id, type_name, prompt):
    if not root_id or not type_name:
        return
    now = time.time()
    with locked(root_id):
        data = _load(root_id)
        data["pending"] = [
            p for p in data["pending"] if now - p.get("ts", 0) < MAX_AGE_SECONDS
        ][-50:]
        data["pending"].append({
            "type_name": str(type_name),
            "prompt": (prompt or "")[:500],
            "ts": now,
        })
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
        _save(root, data)
        return role
