#!/usr/bin/env python3
"""Correlate sanitized discovery records using explicit identifiers only."""
import json
from pathlib import Path
import sys

DELEGATION_TOOL = "Agent"
# Claude Code 2.1.332 reports a failed tool call as PostToolUseFailure with the same tool_use_id
# instead of PostToolUse (observed in the controlled-run preflight).
TOOL_TERMINAL_EVENTS = ("PostToolUse", "PostToolUseFailure")


def unresolved(kind, classification, event, required):
    return {
        "kind": kind,
        "classification": classification,
        "event": event["discovery_event_id"],
        "required": required,
    }


def pair(events, first, seconds, key_fields, kind, relationship):
    """Pair exactly one `first` with exactly one terminal event (any of `seconds`) per explicit key.

    Events missing a key field, keys with no partner and keys with duplicates all stay visible as
    UNAVAILABLE or AMBIGUOUS. Order and timestamps are never consulted.
    """
    relationships, problems, groups = [], [], {}
    for event in events:
        name = event.get("hook_event_name")
        if name != first and name not in seconds:
            continue
        missing = [field for field in key_fields[-1:] if not event.get(field)]
        if missing:
            problems.append(unresolved(kind, "UNAVAILABLE", event, missing[0]))
            continue
        key = tuple(event.get(field) for field in key_fields)
        groups.setdefault(key, {"first": [], "second": []})["first" if name == first else "second"].append(event)
    second = seconds[0]
    for key, group in groups.items():
        left, right = group["first"], group["second"]
        if len(left) == 1 and len(right) == 1:
            relationships.append(relationship(left[0], right[0]))
        elif not left:
            problems.extend(unresolved(kind, "UNAVAILABLE", e, "matching_" + first) for e in right)
        elif not right:
            problems.extend(unresolved(kind, "UNAVAILABLE", e, "matching_" + second) for e in left)
        else:
            problems.extend(unresolved(kind, "AMBIGUOUS", e, "unique_" + first + "_" + second)
                            for e in left + right)
    return relationships, problems


def correlate(records):
    def tool_pair(pre, post):
        return {
            "kind": "tool_pre_post", "classification": "EXPLICIT", "basis": "session_id+agent_id+tool_use_id",
            "pre_event": pre["discovery_event_id"], "post_event": post["discovery_event_id"],
            "session_id": post.get("session_id"), "agent_id": post.get("agent_id"),
            "tool_name": post.get("tool_name"), "tool_use_id": post["tool_use_id"],
            "post_hook_event": post["hook_event_name"],
        }

    def lifecycle_pair(start, stop):
        return {
            "kind": "subagent_lifecycle", "classification": "EXPLICIT", "basis": "session_id+agent_id",
            "start_event": start["discovery_event_id"], "stop_event": stop["discovery_event_id"],
            "session_id": stop.get("session_id"), "agent_id": stop["agent_id"],
            "agent_type": stop.get("agent_type") or start.get("agent_type"),
        }

    tool_relationships, tool_problems = pair(
        records, "PreToolUse", TOOL_TERMINAL_EVENTS, ("session_id", "agent_id", "tool_use_id"), "tool_pre_post", tool_pair)
    life_relationships, life_problems = pair(
        records, "SubagentStart", ("SubagentStop",), ("session_id", "agent_id"), "subagent_lifecycle", lifecycle_pair)
    relationships = tool_relationships + life_relationships
    problems = tool_problems + life_problems

    pre_tools = [r for r in records if r.get("hook_event_name") == "PreToolUse" and r.get("tool_use_id")]
    post_tools = [r for r in records if r.get("hook_event_name") == "PostToolUse" and r.get("tool_use_id")]
    starts = [r for r in records if r.get("hook_event_name") == "SubagentStart" and r.get("agent_id")]
    stops = [r for r in records if r.get("hook_event_name") == "SubagentStop" and r.get("agent_id")]
    subagent_events = starts + stops
    delegation_targets = set()
    linked_calls = set()
    for event in subagent_events:
        parent_id = event.get("parent_tool_use_id")
        if not parent_id:
            continue
        matches = [pre for pre in pre_tools if pre.get("tool_name") == DELEGATION_TOOL and
                   pre.get("session_id") == event.get("session_id") and pre.get("tool_use_id") == parent_id]
        if len(matches) == 1:
            relationships.append({
                "kind": "delegation", "classification": "EXPLICIT", "basis": "parent_tool_use_id",
                "agent_pre_event": matches[0]["discovery_event_id"],
                "subagent_event": event["discovery_event_id"], "session_id": event.get("session_id"),
                "agent_id": event.get("agent_id"), "delegation_tool_use_id": parent_id,
            })
            delegation_targets.add(event["discovery_event_id"])
            linked_calls.add((event.get("session_id"), parent_id))
        elif len(matches) > 1:
            problems.append(unresolved("delegation", "AMBIGUOUS", event, "unique_parent_Agent_call"))
        else:
            problems.append(unresolved("delegation", "UNAVAILABLE", event, "matching_parent_Agent_call"))

    for post in post_tools:
        if post.get("tool_name") != DELEGATION_TOOL:
            continue
        result_ids = post.get("tool_response_identifiers") or {}
        returned_agent = result_ids.get("agentId") or result_ids.get("agent_id")
        if not returned_agent:
            problems.append(unresolved("delegation", "UNAVAILABLE", post, "returned_agent_id"))
            continue
        matches = [event for event in subagent_events if event.get("session_id") == post.get("session_id")
                   and event.get("agent_id") == returned_agent]
        if not matches:
            problems.append(unresolved("delegation", "UNAVAILABLE", post, "matching_subagent_agent_id"))
        for event in matches:
            relationships.append({
                "kind": "delegation", "classification": "EXPLICIT",
                "basis": "Agent.tool_use_id+tool_response.agentId+agent_id",
                "agent_post_event": post["discovery_event_id"],
                "subagent_event": event["discovery_event_id"], "session_id": post.get("session_id"),
                "agent_id": returned_agent, "delegation_tool_use_id": post["tool_use_id"],
            })
            delegation_targets.add(event["discovery_event_id"])
            linked_calls.add((post.get("session_id"), post["tool_use_id"]))

    for start in starts:
        if start["discovery_event_id"] not in delegation_targets and not any(
                problem["kind"] == "delegation" and problem["event"] == start["discovery_event_id"]
                for problem in problems):
            problems.append(unresolved("delegation", "UNAVAILABLE", start, "parent_or_returned_agent_id"))

    agent_calls = {(r.get("session_id"), r["tool_use_id"]) for r in pre_tools + post_tools
                   if r.get("tool_name") == DELEGATION_TOOL}
    return {"relationships": relationships, "unresolved": problems,
            "summary": summarize(records, relationships, problems, agent_calls, linked_calls)}


def summarize(records, relationships, problems, agent_calls, linked_calls):
    def count(kind, classification=None, required=None):
        return sum(1 for p in problems if p["kind"] == kind
                   and (classification is None or p["classification"] == classification)
                   and (required is None or p["required"] == required))

    accepted = [r for r in records if r.get("probe_status", "ok") == "ok"]
    rejected = {}
    for record in records:
        if record.get("probe_status", "ok") != "ok":
            reason = record.get("error_category") or "unknown"
            rejected[reason] = rejected.get(reason, 0) + 1
    by_event = {}
    for record in accepted:
        name = record.get("hook_event_name") or "unnamed"
        by_event[name] = by_event.get(name, 0) + 1
    return {
        "events_total": len(records),
        "events_accepted": len(accepted),
        "events_rejected": rejected,
        "events_by_hook": dict(sorted(by_event.items())),
        "tool_pairs_explicit": sum(1 for r in relationships if r["kind"] == "tool_pre_post"),
        "tool_pairs_with_failure": sum(1 for r in relationships if r["kind"] == "tool_pre_post"
                                       and r["post_hook_event"] == "PostToolUseFailure"),
        "tool_pre_unmatched": count("tool_pre_post", "UNAVAILABLE", "matching_PostToolUse"),
        "tool_post_unmatched": count("tool_pre_post", "UNAVAILABLE", "matching_PreToolUse"),
        "tool_events_missing_tool_use_id": count("tool_pre_post", "UNAVAILABLE", "tool_use_id"),
        "tool_events_ambiguous": count("tool_pre_post", "AMBIGUOUS"),
        "subagent_lifecycle_pairs": sum(1 for r in relationships if r["kind"] == "subagent_lifecycle"),
        "subagent_start_unmatched": count("subagent_lifecycle", "UNAVAILABLE", "matching_SubagentStop"),
        "subagent_stop_unmatched": count("subagent_lifecycle", "UNAVAILABLE", "matching_SubagentStart"),
        "subagent_events_missing_agent_id": count("subagent_lifecycle", "UNAVAILABLE", "agent_id"),
        "subagent_events_ambiguous": count("subagent_lifecycle", "AMBIGUOUS"),
        "delegation_calls": len(agent_calls),
        "delegation_calls_linked": len(agent_calls & linked_calls),
        "delegation_calls_unlinked": len(agent_calls - linked_calls),
        "delegation_unresolved": count("delegation"),
    }


def main():
    if len(sys.argv) != 2:
        return 2
    records = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines() if line.strip()]
    print(json.dumps(correlate(records), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
