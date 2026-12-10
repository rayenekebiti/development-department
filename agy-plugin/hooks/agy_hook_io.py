#!/usr/bin/env python3
"""Shared stdin/stdout helpers for Antigravity (agy) lifecycle hooks.

Antigravity sends camelCase JSON payloads on stdin and parses stdout strictly
with protojson. Unrecognized keys cause deserialization to fail open.
"""
import json
import os
import sys


def read_event():
    """Read and parse the JSON hook payload from stdin, or return None."""
    try:
        data = json.load(sys.stdin)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def tool_name(event):
    return ((event or {}).get("toolCall") or {}).get("name") or ""


def tool_args(event):
    args = ((event or {}).get("toolCall") or {}).get("args")
    return args if isinstance(args, dict) else {}


def emit(payload):
    print(json.dumps(payload))


def allow_pretool():
    emit({"decision": "allow"})


def deny_pretool(reason):
    emit({"decision": "deny", "reason": str(reason)})


def continue_stop(reason):
    emit({"decision": "continue", "reason": str(reason)})


def empty_ok():
    emit({})


def iter_strings(obj):
    """Yield every string value nested inside a JSON-like object."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from iter_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from iter_strings(v)


def last_assistant_text(transcript_path):
    """Extract the most recent PLANNER_RESPONSE text from an agy transcript.jsonl."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return ""
    full_path = os.path.join(os.path.dirname(transcript_path), "transcript_full.jsonl")
    target = full_path if os.path.isfile(full_path) else transcript_path
    try:
        with open(target, encoding="utf-8") as f:
            lines = f.readlines()[-200:]
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") not in ("PLANNER_RESPONSE", "assistant"):
            continue
        content = entry.get("content")
        if isinstance(content, str) and content.strip():
            return content
        msg = (entry.get("message") or {}).get("content")
        if isinstance(msg, str) and msg.strip():
            return msg
    return ""


def repo_hooks_dir():
    """Return the shared development-department/hooks directory if present."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.abspath(os.path.join(here, "..", "..", "hooks")),
        os.path.abspath(os.path.join(os.path.realpath(here), "..", "..", "hooks")),
    ]
    for c in candidates:
        if os.path.isfile(os.path.join(c, "verification.py")):
            return c
    return here
