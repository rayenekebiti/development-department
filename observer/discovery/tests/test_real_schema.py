"""Regression tests built from the hook payload field structure observed with Claude Code 2.1.332.

Every payload below is a SYNTHETIC FIXTURE DERIVED FROM A REAL SCHEMA: the top-level key names,
value types and tool_response keys match what the controlled-run preflight and real run recorded
(see CONTROLLED_RUN.md), but every value is invented. None of this is a real execution trace.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import probe
from correlate import correlate, read_trace

SECRET = "SENSITIVE-VALUE-7c1e"
COMMON = {"transcript_path": f"/tmp/{SECRET}.jsonl", "cwd": f"/tmp/{SECRET}"}


def payload(event, session="s1", agent=None, **fields):
    """A payload with the observed key set for `event`; values are synthetic."""
    body = {"session_id": session, **COMMON, "hook_event_name": event}
    if event != "SessionStart":
        body["prompt_id"] = "prompt-1"
    if agent:
        body.update(agent_id=agent, agent_type="feature-builder")
    if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest"):
        body.update(permission_mode="acceptEdits", effort={"level": "high"},
                    tool_name=fields.pop("tool_name", "Bash"), tool_input={"command": f"echo {SECRET}"})
    body.update(fields)
    return body


def pre(tool_use_id, **kwargs):
    return payload("PreToolUse", tool_use_id=tool_use_id, **kwargs)


def post(tool_use_id, **kwargs):
    kwargs.setdefault("tool_response", {"stdout": SECRET, "stderr": "", "interrupted": False,
                                        "isImage": False, "noOutputExpected": False})
    return payload("PostToolUse", tool_use_id=tool_use_id, duration_ms=12, **kwargs)


def failure(tool_use_id, **kwargs):
    return payload("PostToolUseFailure", tool_use_id=tool_use_id, duration_ms=5,
                   error=f"exit 2: {SECRET}", is_interrupt=False, **kwargs)


def agent_post(tool_use_id, agent_id, **kwargs):
    response = {"isAsync": True, "status": "async_launched", "agentId": agent_id,
                "description": SECRET, "resolvedModel": "model", "prompt": SECRET,
                "outputFile": f"/tmp/{SECRET}", "canReadOutputFile": True, "canContinueAgent": True}
    return post(tool_use_id, tool_name="Agent", tool_response=response, **kwargs)


def sync_agent_post(tool_use_id, agent_id, **kwargs):
    """A completed (synchronous) Agent result, shaped like the observed keys; values are synthetic."""
    response = {"status": "completed", "prompt": SECRET, "agentId": agent_id, "agentType": "feature-builder",
                "content": [{"type": "text", "text": SECRET}], "resolvedModel": "model",
                "totalDurationMs": 4200, "totalTokens": 1234, "totalToolUseCount": 7,
                "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 300,
                          "service_tier": SECRET, "server_tool_use": {"web_search_requests": 0}},
                "toolStats": {"Bash": 3}, "toolsUsed": ["Bash"], "canContinueAgent": True,
                "worktreePath": f"/tmp/{SECRET}", "worktreeBranch": SECRET}
    return post(tool_use_id, tool_name="Agent", tool_response=response, **kwargs)


def subagent(event, agent_id, **kwargs):
    extra = {}
    if event == "SubagentStop":
        extra = {"permission_mode": "acceptEdits", "effort": {"level": "medium"}, "stop_hook_active": False,
                 "agent_transcript_path": f"/tmp/{SECRET}", "last_assistant_message": SECRET,
                 "background_tasks": [], "session_crons": []}
    return payload(event, agent=agent_id, **extra, **kwargs)


def records(*payloads):
    return [probe.sanitize(json.dumps(p)) for p in payloads]


class RealSchemaSanitizationTest(unittest.TestCase):
    def test_observed_payload_shapes_persist_no_values_beyond_the_allowlist(self):
        observed = [
            payload("SessionStart", source="startup"),
            payload("UserPromptSubmit", permission_mode="acceptEdits", prompt=SECRET),
            pre("t1"), post("t1"), failure("t2"),
            payload("PermissionRequest", permission_suggestions=[{"rule": SECRET}]),
            agent_post("t3", "agent-1"),
            subagent("SubagentStart", "agent-1"), subagent("SubagentStop", "agent-1"),
            payload("Stop", permission_mode="acceptEdits", stop_hook_active=False,
                    last_assistant_message=SECRET, background_tasks=[], session_crons=[]),
            payload("SessionEnd", reason="other"),
        ]
        sanitized = records(*observed)
        self.assertNotIn(SECRET, json.dumps(sanitized))
        for source, record in zip(observed, sanitized):
            self.assertEqual(record["probe_status"], "ok")
            self.assertEqual(set(record["payload_schema"]), set(source))
        self.assertEqual(sanitized[6]["tool_response_identifiers"], {"agentId": "agent-1"})

    def test_unexpected_sensitive_fields_keep_only_name_and_type(self):
        sanitized = probe.sanitize(json.dumps(post("t1", api_key=SECRET, headers={"authorization": SECRET},
                                                   tool_response={"token": SECRET, "agentId": "a"})))
        self.assertNotIn(SECRET, json.dumps(sanitized))
        self.assertEqual(sanitized["payload_schema"]["api_key"], "string")
        self.assertEqual(sanitized["tool_response_schema"]["keys"]["token"], "string")
        self.assertEqual(sanitized["tool_response_identifiers"], {"agentId": "a"})


    def test_agent_result_keeps_only_numeric_usage(self):
        record = probe.sanitize(json.dumps(sync_agent_post("t1", "child")))
        self.assertNotIn(SECRET, json.dumps(record))
        self.assertEqual(record["duration_ms"], 12)
        metrics = record["tool_response_metrics"]
        self.assertEqual((metrics["totalTokens"], metrics["totalDurationMs"], metrics["totalToolUseCount"]),
                         (1234, 4200, 7))
        self.assertEqual(metrics["usage"], {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 300})
        self.assertEqual(metrics["usage_schema"]["service_tier"], "string")
        self.assertEqual(metrics["usage_schema"]["server_tool_use"], "object")

    def test_non_agent_results_never_yield_metrics(self):
        response = {"totalTokens": 5, "usage": {"input_tokens": 1}, "stdout": SECRET}
        record = probe.sanitize(json.dumps(post("t1", tool_response=response)))
        self.assertEqual(record["tool_response_metrics"], {})


class RealSchemaCorrelationTest(unittest.TestCase):
    def test_main_and_subagent_tool_pairs_use_explicit_ids(self):
        result = correlate(records(pre("m1"), post("m1"), pre("c1", agent="child"), post("c1", agent="child")))
        pairs = [r for r in result["relationships"] if r["kind"] == "tool_pre_post"]
        self.assertEqual({(p["agent_id"], p["tool_use_id"]) for p in pairs}, {(None, "m1"), ("child", "c1")})
        self.assertEqual(result["summary"]["tool_pairs_explicit"], 2)

    def test_failed_tool_call_pairs_with_post_tool_use_failure(self):
        result = correlate(records(pre("f1"), failure("f1")))
        (relationship,) = result["relationships"]
        self.assertEqual(relationship["post_hook_event"], "PostToolUseFailure")
        self.assertEqual(result["summary"]["tool_pairs_with_failure"], 1)
        self.assertEqual(result["unresolved"], [])

    def test_denied_call_leaves_a_visible_unmatched_pre_and_unlinkable_permission_request(self):
        # Observed: PermissionRequest carries no tool_use_id, and a denied call has no Post event.
        result = correlate(records(pre("d1"), payload("PermissionRequest", permission_suggestions=[])))
        self.assertEqual(result["relationships"], [])
        self.assertEqual(result["summary"]["tool_pre_unmatched"], 1)
        self.assertEqual(result["summary"]["events_by_hook"]["PermissionRequest"], 1)
        self.assertEqual(result["summary"]["permission_requests_unlinkable"], 1)

    def test_missing_tool_use_id_is_counted_not_dropped(self):
        broken = pre("x")
        del broken["tool_use_id"]
        result = correlate(records(broken, post("y")))
        self.assertEqual(result["summary"]["tool_events_missing_tool_use_id"], 1)
        self.assertEqual(result["summary"]["tool_post_unmatched"], 1)

    def test_out_of_order_events_still_pair_and_duplicates_are_ambiguous(self):
        self.assertEqual(correlate(records(post("o1"), pre("o1")))["summary"]["tool_pairs_explicit"], 1)
        duplicate = correlate(records(pre("o2"), post("o2"), post("o2")))
        self.assertEqual(duplicate["summary"]["tool_pairs_explicit"], 0)
        self.assertEqual(duplicate["summary"]["tool_events_ambiguous"], 3)

    def test_same_tool_use_id_never_pairs_across_sessions_or_agents(self):
        result = correlate(records(pre("t", session="s1"), post("t", session="s2"),
                                   pre("u", agent="a"), post("u", agent="b")))
        self.assertEqual(result["summary"]["tool_pairs_explicit"], 0)
        self.assertEqual(result["summary"]["tool_pre_unmatched"], 2)
        self.assertEqual(result["summary"]["tool_post_unmatched"], 2)

    def test_async_agent_delegation_links_through_returned_agent_id(self):
        result = correlate(records(pre("call", tool_name="Agent"), subagent("SubagentStart", "child"),
                                   agent_post("call", "child"), subagent("SubagentStop", "child")))
        summary = result["summary"]
        self.assertEqual((summary["delegation_calls"], summary["delegation_calls_linked"]), (1, 1))
        self.assertEqual(summary["subagent_lifecycle_pairs"], 1)
        self.assertEqual(summary["delegation_unresolved"], 0)

    def test_delegation_usage_comes_from_its_own_result(self):
        result = correlate(records(
            pre("sync", tool_name="Agent"), subagent("SubagentStart", "builder"),
            subagent("SubagentStop", "builder"), sync_agent_post("sync", "builder"),
            pre("async", tool_name="Agent"), subagent("SubagentStart", "reviewer"),
            agent_post("async", "reviewer"), subagent("SubagentStop", "reviewer")))
        by_call = {d["delegation_tool_use_id"]: d for d in result["delegations"]}
        self.assertEqual(by_call["sync"]["usage_status"], "REPORTED")
        self.assertEqual(by_call["sync"]["metrics"]["totalTokens"], 1234)
        self.assertEqual(by_call["sync"]["agent_type"], "feature-builder")
        self.assertEqual(by_call["async"]["usage_status"], "UNAVAILABLE")
        self.assertIsNone(by_call["async"]["metrics"])
        self.assertEqual((result["summary"]["delegation_usage_reported"],
                          result["summary"]["delegation_usage_unavailable"]), (1, 1))

    def test_delegation_without_result_has_no_usage_or_type(self):
        result = correlate(records(pre("lost", tool_name="Agent"), subagent("SubagentStart", "x")))
        (entry,) = result["delegations"]
        self.assertEqual((entry["agent_id"], entry["agent_type"], entry["usage_status"]), (None, None, "UNAVAILABLE"))

    def test_unknown_delegation_stays_unavailable(self):
        no_id = post("call", tool_name="Agent", tool_response={"status": "completed"})
        result = correlate(records(pre("call", tool_name="Agent"), no_id, subagent("SubagentStart", "orphan")))
        summary = result["summary"]
        self.assertEqual((summary["delegation_calls_linked"], summary["delegation_calls_unlinked"]), (0, 1))
        self.assertEqual(summary["subagent_start_unmatched"], 1)
        self.assertEqual({p["required"] for p in result["unresolved"] if p["kind"] == "delegation"},
                         {"returned_agent_id", "parent_or_returned_agent_id"})

    def test_repeated_subagent_stops_belong_to_one_lifecycle(self):
        # Observed: builder and test-writer emitted 2-3 SubagentStop events for one agent_id.
        result = correlate(records(subagent("SubagentStart", "b"), subagent("SubagentStop", "b"),
                                   subagent("SubagentStop", "b"), subagent("SubagentStop", "b")))
        (relationship,) = result["relationships"]
        self.assertEqual(len(relationship["stop_events"]), 3)
        self.assertEqual(result["summary"]["subagent_stop_events_repeated"], 2)
        self.assertEqual([p for p in result["unresolved"] if p["kind"] == "subagent_lifecycle"], [])

    def test_duplicate_subagent_starts_stay_ambiguous(self):
        result = correlate(records(subagent("SubagentStart", "b"), subagent("SubagentStart", "b"),
                                   subagent("SubagentStop", "b")))
        self.assertEqual(result["summary"]["subagent_lifecycle_pairs"], 0)
        self.assertEqual(result["summary"]["subagent_events_ambiguous"], 3)

    def test_lifecycle_never_pairs_across_sessions(self):
        result = correlate(records(subagent("SubagentStart", "a", session="s1"),
                                   subagent("SubagentStop", "a", session="s2")))
        self.assertEqual(result["summary"]["subagent_lifecycle_pairs"], 0)
        self.assertEqual(result["summary"]["subagent_start_unmatched"], 1)
        self.assertEqual(result["summary"]["subagent_stop_unmatched"], 1)

    def test_rejected_probe_records_are_counted(self):
        result = correlate([probe.sanitize(b"{"), probe.sanitize(b"[]"), *records(pre("t"), post("t"))])
        self.assertEqual(result["summary"]["events_total"], 4)
        self.assertEqual(result["summary"]["events_accepted"], 2)
        self.assertEqual(result["summary"]["events_rejected"], {"malformed_json": 1, "non_object_payload": 1})

    def test_malformed_trace_lines_are_counted_not_fatal(self):
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "events.jsonl"
            good = [json.dumps(r) for r in records(pre("t"), post("t"))]
            trace.write_text(good[0] + "\n{truncated\n[1]\n" + good[1] + "\n")
            parsed, malformed = read_trace(trace)
        self.assertEqual((len(parsed), malformed), (2, 2))
        self.assertEqual(correlate(parsed, malformed)["summary"]["trace_lines_malformed"], 2)


if __name__ == "__main__":
    unittest.main()
