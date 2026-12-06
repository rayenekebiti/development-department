#!/usr/bin/env python3
"""Allowlist-only Claude Code hook probe for one disposable discovery run."""
import datetime
import fcntl
import json
import os
from pathlib import Path
import sys
import uuid

TRACE_ENV = "CLAUDE_DISCOVERY_TRACE"
DEFAULT_TRACE = Path(__file__).resolve().parent / "runs" / "events.jsonl"
IDENTIFIERS = (
    "session_id", "run_id", "prompt_id", "agent_id", "agent_type", "subagent_id", "subagent_type",
    "parent_agent_id", "parent_agent_type", "delegation_id", "parent_delegation_id", "tool_name",
    "tool_use_id", "tool_call_id", "parent_tool_use_id",
)
# Numeric Agent-result fields observed with Claude Code 2.1.332. Only numbers are kept.
AGENT_RESULT_METRICS = ("totalTokens", "totalDurationMs", "totalToolUseCount")
DELEGATION_TOOL = "Agent"
RESULT_IDENTIFIERS = (
    "agentId", "agent_id", "agentType", "agent_type", "parentToolUseId", "parent_tool_use_id",
    "toolUseId", "tool_use_id",
)


def json_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return "unknown"


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def agent_metrics(response):
    """Numeric totals of an Agent result and the numeric fields of its `usage`; never text."""
    metrics = {key: response[key] for key in AGENT_RESULT_METRICS if is_number(response.get(key))}
    usage = response.get("usage")
    if isinstance(usage, dict):
        metrics["usage"] = {key: value for key, value in usage.items() if is_number(value)}
        metrics["usage_schema"] = {key: json_type(value) for key, value in usage.items()}
    return metrics


def result_schema(value):
    """Record result structure and explicit correlation IDs, never general result values."""
    schema = {"type": json_type(value)}
    if isinstance(value, dict):
        schema["keys"] = {key: json_type(item) for key, item in value.items()}
    elif isinstance(value, list):
        schema["item_types"] = sorted({json_type(item) for item in value})
    return schema


def new_record(status="ok", error_category=None):
    return {
        "discovery_event_id": str(uuid.uuid4()),
        "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "hook_event_name": None,
        "probe_status": status,
        "error_category": error_category,
        "payload_schema": {},
        "tool_response_schema": None,
        "tool_response_identifiers": {},
        "tool_response_metrics": {},
        "duration_ms": None,
        **{key: None for key in IDENTIFIERS},
    }


def sanitize(raw):
    if not raw.strip():
        return new_record("invalid_input", "empty_input")
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return new_record("invalid_input", "malformed_json")
    if not isinstance(payload, dict):
        return new_record("invalid_input", "non_object_payload")

    record = new_record()
    record["payload_schema"] = {key: json_type(value) for key, value in payload.items()}
    event_name = payload.get("hook_event_name")
    if isinstance(event_name, str):
        record["hook_event_name"] = event_name
    for key in IDENTIFIERS:
        value = payload.get(key)
        if isinstance(value, str):
            record[key] = value
    if is_number(payload.get("duration_ms")):
        record["duration_ms"] = payload["duration_ms"]
    if "tool_response" in payload:
        response = payload["tool_response"]
        record["tool_response_schema"] = result_schema(response)
        if isinstance(response, dict):
            record["tool_response_identifiers"] = {
                key: response[key] for key in RESULT_IDENTIFIERS if isinstance(response.get(key), str)
            }
            if record["tool_name"] == DELEGATION_TOOL:
                record["tool_response_metrics"] = agent_metrics(response)
    return record


def append_record(path, record):
    """Serialize complete records and assign order while holding an advisory lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stream.seek(0)
        record["observation_sequence"] = sum(1 for _ in stream) + 1
        stream.seek(0, os.SEEK_END)
        stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def main():
    try:
        raw = sys.stdin.buffer.read()
        record = sanitize(raw)
    except Exception:
        record = new_record("error", "input_read_error")

    trace = Path(os.environ.get(TRACE_ENV, DEFAULT_TRACE))
    try:
        append_record(trace, record)
    except Exception:
        record["probe_status"] = "error"
        record["error_category"] = "storage_error"
        try:
            append_record(trace.with_suffix(".errors.jsonl"), record)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
