from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from correlate import correlate


def event(number, name, **identifiers):
    return {
        "discovery_event_id": f"event-{number}",
        "observation_sequence": number,
        "observed_at": "2026-01-01T00:00:00+00:00",
        "hook_event_name": name,
        "session_id": None,
        "agent_id": None,
        "tool_name": None,
        "tool_use_id": None,
        "parent_tool_use_id": None,
        "tool_response_identifiers": {},
        **identifiers,
    }


class CorrelationTest(unittest.TestCase):
    def test_explicit_tool_pair(self):
        records = [
            event(1, "PreToolUse", session_id="s", agent_id="a", tool_use_id="t"),
            event(2, "PostToolUse", session_id="s", agent_id="a", tool_use_id="t"),
        ]
        result = correlate(records)
        self.assertEqual(len(result["relationships"]), 1)
        self.assertEqual(result["relationships"][0]["classification"], "EXPLICIT")
        self.assertEqual(result["unresolved"], [])

    def test_tool_pair_does_not_cross_sessions(self):
        records = [
            event(1, "PreToolUse", session_id="one", agent_id="a", tool_use_id="t"),
            event(2, "PostToolUse", session_id="two", agent_id="a", tool_use_id="t"),
        ]
        result = correlate(records)
        self.assertEqual(result["relationships"], [])
        self.assertEqual({p["classification"] for p in result["unresolved"]}, {"UNAVAILABLE"})

    def test_duplicate_tool_candidates_are_ambiguous(self):
        records = [
            event(1, "PreToolUse", session_id="s", agent_id="a", tool_use_id="t"),
            event(2, "PreToolUse", session_id="s", agent_id="a", tool_use_id="t"),
            event(3, "PostToolUse", session_id="s", agent_id="a", tool_use_id="t"),
        ]
        result = correlate(records)
        self.assertEqual(result["relationships"], [])
        self.assertIn("AMBIGUOUS", {p["classification"] for p in result["unresolved"]})

    def test_returned_agent_id_links_delegation_and_lifecycle(self):
        records = [
            event(1, "PreToolUse", session_id="s", tool_name="Agent", tool_use_id="delegate"),
            event(2, "SubagentStart", session_id="s", agent_id="child", agent_type="feature-builder"),
            event(3, "SubagentStop", session_id="s", agent_id="child", agent_type="feature-builder"),
            event(4, "PostToolUse", session_id="s", tool_name="Agent", tool_use_id="delegate",
                  tool_response_identifiers={"agentId": "child"}),
        ]
        result = correlate(records)
        delegations = [r for r in result["relationships"] if r["kind"] == "delegation"]
        lifecycle = [r for r in result["relationships"] if r["kind"] == "subagent_lifecycle"]
        self.assertEqual(len(delegations), 2)
        self.assertTrue(all(r["classification"] == "EXPLICIT" for r in delegations))
        self.assertEqual(len(lifecycle), 1)
        delegation_problems = [p for p in result["unresolved"] if p["kind"] == "delegation"]
        self.assertEqual(delegation_problems, [])

    def test_direct_parent_tool_use_id_links_delegation(self):
        records = [
            event(1, "PreToolUse", session_id="s", tool_name="Agent", tool_use_id="delegate"),
            event(2, "SubagentStart", session_id="s", agent_id="child", parent_tool_use_id="delegate"),
        ]
        result = correlate(records)
        delegation = [r for r in result["relationships"] if r["kind"] == "delegation"]
        self.assertEqual(len(delegation), 1)
        self.assertEqual(delegation[0]["basis"], "parent_tool_use_id")

    def test_unmatched_direct_parent_is_unavailable(self):
        records = [event(1, "SubagentStart", session_id="s", agent_id="child", parent_tool_use_id="missing")]
        result = correlate(records)
        problem = [p for p in result["unresolved"] if p["kind"] == "delegation"]
        self.assertEqual(len(problem), 1)
        self.assertEqual(problem[0]["classification"], "UNAVAILABLE")

    def test_timestamp_and_sequence_never_create_delegation(self):
        records = [
            event(1, "PreToolUse", session_id="s", tool_name="Agent", tool_use_id="delegate"),
            event(2, "SubagentStart", session_id="s", agent_id="child"),
        ]
        result = correlate(records)
        self.assertEqual([r for r in result["relationships"] if r["kind"] == "delegation"], [])
        problem = [p for p in result["unresolved"] if p["kind"] == "delegation"]
        self.assertEqual(len(problem), 1)
        self.assertEqual(problem[0]["event"], "event-2")
        self.assertTrue(all(p["classification"] == "UNAVAILABLE" for p in problem))

    def test_main_agent_tool_pair_can_have_absent_agent_id(self):
        records = [
            event(1, "PreToolUse", session_id="s", tool_use_id="t"),
            event(2, "PostToolUse", session_id="s", tool_use_id="t"),
        ]
        result = correlate(records)
        self.assertEqual(len(result["relationships"]), 1)
        self.assertIsNone(result["relationships"][0]["agent_id"])


if __name__ == "__main__":
    unittest.main()
