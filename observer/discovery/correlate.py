#!/usr/bin/env python3
"""Correlate sanitized discovery records using explicit identifiers only."""
import json
from pathlib import Path
import sys


def unresolved(kind, classification, event, required):
    return {
        "kind": kind,
        "classification": classification,
        "event": event["discovery_event_id"],
        "required": required,
    }


def correlate(records):
    relationships = []
    problems = []
    pre_tools = [r for r in records if r.get("hook_event_name") == "PreToolUse" and r.get("tool_use_id")]
    post_tools = [r for r in records if r.get("hook_event_name") == "PostToolUse" and r.get("tool_use_id")]

    def same_call(left, right):
        return (left.get("session_id"), left.get("agent_id"), left.get("tool_use_id")) == \
               (right.get("session_id"), right.get("agent_id"), right.get("tool_use_id"))

    for post in post_tools:
        matches = [pre for pre in pre_tools if same_call(pre, post)]
        if len(matches) == 1:
            relationships.append({
                "kind": "tool_pre_post", "classification": "EXPLICIT",
                "basis": "session_id+agent_id+tool_use_id",
                "pre_event": matches[0]["discovery_event_id"], "post_event": post["discovery_event_id"],
                "session_id": post.get("session_id"), "agent_id": post.get("agent_id"),
                "tool_use_id": post["tool_use_id"],
            })
        elif not matches:
            problems.append(unresolved("tool_pre_post", "UNAVAILABLE", post, "matching_PreToolUse"))
        else:
            problems.append(unresolved("tool_pre_post", "AMBIGUOUS", post, "unique_matching_PreToolUse"))
    for pre in pre_tools:
        if not any(same_call(pre, post) for post in post_tools):
            problems.append(unresolved("tool_pre_post", "UNAVAILABLE", pre, "matching_PostToolUse"))

    starts = [r for r in records if r.get("hook_event_name") == "SubagentStart" and r.get("agent_id")]
    stops = [r for r in records if r.get("hook_event_name") == "SubagentStop" and r.get("agent_id")]
    for stop in stops:
        matches = [start for start in starts
                   if (start.get("session_id"), start.get("agent_id")) ==
                      (stop.get("session_id"), stop.get("agent_id"))]
        if len(matches) == 1:
            relationships.append({
                "kind": "subagent_lifecycle", "classification": "EXPLICIT", "basis": "session_id+agent_id",
                "start_event": matches[0]["discovery_event_id"], "stop_event": stop["discovery_event_id"],
                "session_id": stop.get("session_id"), "agent_id": stop["agent_id"],
            })
        elif not matches:
            problems.append(unresolved("subagent_lifecycle", "UNAVAILABLE", stop, "matching_SubagentStart"))
        else:
            problems.append(unresolved("subagent_lifecycle", "AMBIGUOUS", stop, "unique_matching_SubagentStart"))
    for start in starts:
        if not any((start.get("session_id"), start.get("agent_id")) ==
                   (stop.get("session_id"), stop.get("agent_id")) for stop in stops):
            problems.append(unresolved("subagent_lifecycle", "UNAVAILABLE", start, "matching_SubagentStop"))

    subagent_events = starts + stops
    delegation_targets = set()
    for event in subagent_events:
        parent_id = event.get("parent_tool_use_id")
        if not parent_id:
            continue
        matches = [pre for pre in pre_tools if pre.get("tool_name") == "Agent" and
                   pre.get("session_id") == event.get("session_id") and pre.get("tool_use_id") == parent_id]
        if len(matches) == 1:
            relationships.append({
                "kind": "delegation", "classification": "EXPLICIT", "basis": "parent_tool_use_id",
                "agent_pre_event": matches[0]["discovery_event_id"],
                "subagent_event": event["discovery_event_id"], "session_id": event.get("session_id"),
                "agent_id": event.get("agent_id"), "delegation_tool_use_id": parent_id,
            })
            delegation_targets.add(event["discovery_event_id"])
        elif len(matches) > 1:
            problems.append(unresolved("delegation", "AMBIGUOUS", event, "unique_parent_Agent_call"))

    for post in post_tools:
        if post.get("tool_name") != "Agent":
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

    for start in starts:
        if start["discovery_event_id"] not in delegation_targets and not any(
                problem["kind"] == "delegation" and problem["event"] == start["discovery_event_id"]
                for problem in problems):
            problems.append(unresolved("delegation", "UNAVAILABLE", start, "parent_or_returned_agent_id"))

    return {"relationships": relationships, "unresolved": problems}


def main():
    if len(sys.argv) != 2:
        return 2
    records = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()]
    print(json.dumps(correlate(records), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
