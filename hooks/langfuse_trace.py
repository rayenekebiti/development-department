#!/usr/bin/env python3
"""Stop hook: export sanitized turn/context/token traces to Langfuse.

Reads LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, and LANGFUSE_BASE_URL (or
LANGFUSE_HOST, default https://cloud.langfuse.com). When keys are unset, exits
immediately as a no-op. Uses stdlib only and always fails open so unreachable
telemetry never blocks agent work.
"""
import base64
import datetime
import http.client
import json
import os
import re
import sys
import urllib.parse
import uuid

SECRET_PATTERNS = (
    re.compile(r"\b(sk|rk)_(live|test)_[0-9A-Za-z]{10,}\b"),
    re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}\b"),
)


def redact(text):
    out = str(text or "")
    for pat in SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_transcript(transcript_path):
    """Extract model, token totals, tool names, and last assistant summary."""
    summary = {
        "model": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "turns": 0,
        "tools": [],
        "last_output": "",
    }
    if not transcript_path or not os.path.isfile(transcript_path):
        return summary
    try:
        with open(transcript_path, encoding="utf-8") as f:
            lines = f.readlines()[-400:]
    except OSError:
        return summary

    tools = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        # Antigravity transcript.jsonl format
        if etype == "PLANNER_RESPONSE":
            summary["turns"] += 1
            if entry.get("model"):
                summary["model"] = str(entry["model"])
            summary["input_tokens"] += int(entry.get("input_tokens") or 0)
            summary["output_tokens"] += int(entry.get("output_tokens") or 0)
            summary["cache_read_tokens"] += int(entry.get("cache_read_tokens") or 0)
            for tc in entry.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("name"):
                    tools.append(str(tc["name"]))
            content = entry.get("content")
            if isinstance(content, str) and content.strip():
                summary["last_output"] = content
        # Claude Code transcript JSONL format
        elif etype == "assistant":
            summary["turns"] += 1
            msg = entry.get("message") or {}
            if msg.get("model"):
                summary["model"] = str(msg["model"])
            usage = msg.get("usage") or {}
            summary["input_tokens"] += int(usage.get("input_tokens") or 0)
            summary["output_tokens"] += int(usage.get("output_tokens") or 0)
            summary["cache_read_tokens"] += int(usage.get("cache_read_input_tokens") or 0)
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                summary["last_output"] = content
            elif isinstance(content, list):
                texts = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and block.get("text"):
                        texts.append(str(block["text"]))
                    elif block.get("type") == "tool_use" and block.get("name"):
                        tools.append(str(block["name"]))
                if texts:
                    summary["last_output"] = "\n".join(texts)

    summary["tools"] = tools[-50:]
    return summary


def build_batch(session_id, cwd, transcript_summary, runtime, last_user_input=""):
    now = utc_now()
    trace_id = session_id or uuid.uuid4().hex
    gen_id = uuid.uuid4().hex
    out_preview = redact(transcript_summary["last_output"])[-2000:]
    in_preview = redact(last_user_input)[-1000:]
    return {
        "batch": [
            {
                "id": uuid.uuid4().hex,
                "type": "trace-create",
                "timestamp": now,
                "body": {
                    "id": trace_id,
                    "name": f"development-department:{runtime}",
                    "input": in_preview,
                    "output": out_preview,
                    "metadata": {
                        "cwd": cwd,
                        "runtime": runtime,
                        "turns": transcript_summary["turns"],
                        "tools": transcript_summary["tools"],
                        "cache_read_tokens": transcript_summary["cache_read_tokens"],
                    },
                },
            },
            {
                "id": uuid.uuid4().hex,
                "type": "generation-create",
                "timestamp": now,
                "body": {
                    "id": gen_id,
                    "traceId": trace_id,
                    "name": "session-context-summary",
                    "model": transcript_summary["model"] or "unknown",
                    "input": in_preview,
                    "output": out_preview,
                    "usage": {
                        "input": transcript_summary["input_tokens"],
                        "output": transcript_summary["output_tokens"],
                        "total": transcript_summary["input_tokens"] + transcript_summary["output_tokens"],
                        "unit": "TOKENS",
                    },
                },
            },
        ]
    }


def send_batch(batch, public_key, secret_key, base_url, timeout=5):
    url = base_url.rstrip("/") + "/api/public/ingestion"
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Unsupported URL scheme")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    token = base64.b64encode(f"{public_key}:{secret_key}".encode("utf-8")).decode("ascii")
    body = json.dumps(batch).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Basic {token}",
    }
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parsed.hostname, parsed.port, timeout=timeout)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


def trace_event(event, runtime="claude"):
    pub = (os.environ.get("LANGFUSE_PUBLIC_KEY") or "").strip()
    sec = (os.environ.get("LANGFUSE_SECRET_KEY") or "").strip()
    if not pub or not sec:
        return False
    base = (os.environ.get("LANGFUSE_BASE_URL") or os.environ.get("LANGFUSE_HOST") or "https://cloud.langfuse.com").strip()
    session_id = str(event.get("conversationId") or event.get("session_id") or "")
    transcript_path = str(event.get("transcriptPath") or event.get("transcript_path") or "")
    cwd = str(event.get("cwd") or "")
    last_user = str(event.get("lastUserInput") or "")
    summary = parse_transcript(transcript_path)
    if not summary["model"] and event.get("modelName"):
        summary["model"] = str(event["modelName"])
    batch = build_batch(session_id, cwd, summary, runtime=runtime, last_user_input=last_user)
    try:
        status = send_batch(batch, pub, sec, base)
        return 200 <= status < 300
    except (http.client.HTTPException, OSError, ValueError):
        return False


def main():
    try:
        event = json.load(sys.stdin)
    except Exception:
        return 0
    if isinstance(event, dict):
        trace_event(event, runtime="claude")
    return 0


if __name__ == "__main__":
    sys.exit(main())
