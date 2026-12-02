import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
PROBE = ROOT / "observer" / "discovery" / "probe.py"
HOOKS = ROOT / "hooks"


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.trace = self.directory / "events.jsonl"

    def tearDown(self):
        self.temp.cleanup()

    def run_probe(self, payload, trace=None):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        env = os.environ.copy()
        env["CLAUDE_DISCOVERY_TRACE"] = str(trace or self.trace)
        return subprocess.run([sys.executable, "-I", str(PROBE)], input=payload, capture_output=True,
                              env=env, timeout=10, check=False)

    def records(self, trace=None):
        return [json.loads(line) for line in (trace or self.trace).read_text().splitlines()]

    def assert_quiet_success(self, result):
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")

    def test_minimal_valid_payload(self):
        self.assert_quiet_success(self.run_probe({"hook_event_name": "SessionStart"}))
        (record,) = self.records()
        self.assertEqual(record["hook_event_name"], "SessionStart")
        self.assertEqual(record["probe_status"], "ok")
        self.assertIsNone(record["error_category"])
        self.assertEqual(record["payload_schema"], {"hook_event_name": "string"})
        self.assertEqual(record["observation_sequence"], 1)
        self.assertTrue(record["discovery_event_id"])
        self.assertTrue(record["observed_at"])

    def test_representative_identifiers_and_result_structure(self):
        payload = {
            "hook_event_name": "PostToolUse", "session_id": "session-123", "agent_id": "agent-456",
            "agent_type": "feature-builder", "parent_tool_use_id": "delegation-789", "tool_name": "Agent",
            "tool_use_id": "tool-012",
            "tool_response": {"agentId": "agent-456", "exitCode": 0, "stdout": "raw output"},
        }
        self.assert_quiet_success(self.run_probe(payload))
        (record,) = self.records()
        for key in ("session_id", "agent_id", "agent_type", "parent_tool_use_id", "tool_name", "tool_use_id"):
            self.assertEqual(record[key], payload[key])
        self.assertEqual(record["tool_response_identifiers"], {"agentId": "agent-456"})
        self.assertEqual(record["tool_response_schema"], {
            "type": "object", "keys": {"agentId": "string", "exitCode": "number", "stdout": "string"}
        })
        self.assertNotIn("raw output", self.trace.read_text())

    def test_forbidden_raw_content_is_not_persisted(self):
        forbidden = ["PROMPT BODY 7f6e65c1", "SOURCE CODE 48d167fc", "SHELL COMMAND 573db0f2",
                     "TOOL OUTPUT 0f533cc5", "ASSISTANT REPORT 4e4a26d4", "SECRET VALUE 18685c32"]
        payload = {
            "hook_event_name": "PostToolUse", "prompt": forbidden[0], "source": forbidden[1],
            "tool_input": {"command": forbidden[2], "env": {"TOKEN": forbidden[5]}},
            "tool_response": {"stdout": forbidden[3]}, "last_assistant_message": forbidden[4],
            "transcript_path": "/disposable/transcript.jsonl",
        }
        self.assert_quiet_success(self.run_probe(payload))
        persisted = self.trace.read_text()
        for value in forbidden:
            self.assertNotIn(value, persisted)
        (record,) = self.records()
        self.assertEqual(record["payload_schema"]["tool_input"], "object")
        self.assertEqual(record["payload_schema"]["transcript_path"], "string")
        self.assertEqual(record["tool_response_schema"], {"type": "object", "keys": {"stdout": "string"}})

    def test_missing_optional_fields_are_null(self):
        self.assert_quiet_success(self.run_probe({}))
        (record,) = self.records()
        self.assertIsNone(record["hook_event_name"])
        self.assertIsNone(record["session_id"])
        self.assertIsNone(record["agent_id"])
        self.assertIsNone(record["tool_use_id"])
        self.assertIsNone(record["tool_response_schema"])

    def test_unknown_fields_record_only_names_and_types(self):
        payload = {
            "hook_event_name": "PreToolUse", "unknown_object": {"secret": "OBJECT VALUE 9d31"},
            "unknown_array": ["ARRAY VALUE 71ac"], "unknown_number": 42,
            "unknown_boolean": True, "unknown_null": None,
        }
        self.assert_quiet_success(self.run_probe(payload))
        persisted = self.trace.read_text()
        self.assertNotIn("OBJECT VALUE 9d31", persisted)
        self.assertNotIn("ARRAY VALUE 71ac", persisted)
        (record,) = self.records()
        self.assertEqual(record["payload_schema"]["unknown_object"], "object")
        self.assertEqual(record["payload_schema"]["unknown_array"], "array")
        self.assertEqual(record["payload_schema"]["unknown_number"], "number")
        self.assertEqual(record["payload_schema"]["unknown_boolean"], "boolean")
        self.assertEqual(record["payload_schema"]["unknown_null"], "null")

    def test_empty_standard_input(self):
        self.assert_quiet_success(self.run_probe(b""))
        (record,) = self.records()
        self.assertEqual(record["probe_status"], "invalid_input")
        self.assertEqual(record["error_category"], "empty_input")

    def test_malformed_json(self):
        self.assert_quiet_success(self.run_probe(b'{"prompt":"DO NOT PERSIST"'))
        (record,) = self.records()
        self.assertEqual(record["probe_status"], "invalid_input")
        self.assertEqual(record["error_category"], "malformed_json")
        self.assertNotIn("DO NOT PERSIST", self.trace.read_text())

    def test_non_object_json_values(self):
        for index, value in enumerate(([1, 2], "text", 7, True, None)):
            with self.subTest(value=value):
                trace = self.directory / f"non-object-{index}.jsonl"
                self.assert_quiet_success(self.run_probe(value, trace=trace))
                (record,) = self.records(trace)
                self.assertEqual(record["probe_status"], "invalid_input")
                self.assertEqual(record["error_category"], "non_object_payload")

    def test_concurrent_writes_are_complete_and_uniquely_sequenced(self):
        count = 20
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda n: self.run_probe({
                "hook_event_name": "PreToolUse", "session_id": "concurrent-session",
                "tool_use_id": f"tool-{n:02}",
            }), range(count)))
        for result in results:
            self.assert_quiet_success(result)
        records = self.records()
        self.assertEqual(len(records), count)
        self.assertEqual(sorted(r["observation_sequence"] for r in records), list(range(1, count + 1)))
        self.assertEqual(len({r["discovery_event_id"] for r in records}), count)
        self.assertEqual({r["tool_use_id"] for r in records}, {f"tool-{n:02}" for n in range(count)})

    def test_storage_failure_is_local_and_sanitized(self):
        self.trace.mkdir()
        self.assert_quiet_success(self.run_probe({"prompt": "NEVER STORE THIS"}))
        error_trace = self.directory / "events.errors.jsonl"
        (record,) = self.records(error_trace)
        self.assertEqual(record["probe_status"], "error")
        self.assertEqual(record["error_category"], "storage_error")
        self.assertNotIn("NEVER STORE THIS", error_trace.read_text())

    def test_existing_hook_decisions_are_unchanged(self):
        cases = [
            ("readonly_guard.py", [], {"tool_input": {"command": "touch forbidden"}}),
            ("readonly_guard.py", [], {"tool_input": {"command": "git status"}}),
            ("live_key_guard.py", [], {"tool_input": {"command": "sk_live_abcdefghij"}}),
            ("evidence_gate.py", [], {"last_assistant_message": "Implemented the change."}),
            ("evidence_gate.py", [], {"last_assistant_message": "3 tests passed."}),
            ("team_loop.py", ["stop"], {"session_id": "s", "last_assistant_message": "STATUS: IN PROGRESS - next: test"}),
            ("team_loop.py", ["stop"], {"session_id": "s", "last_assistant_message": "STATUS: VERIFIED"}),
            ("format_if_configured.py", [], {"hook_event_name": "PostToolUse", "tool_input": {}}),
        ]
        for index, (hook, args, payload) in enumerate(cases):
            with self.subTest(hook=hook, args=args, index=index):
                raw = json.dumps(payload).encode()
                baseline_env = os.environ.copy()
                baseline_env["HOME"] = str(self.directory / f"baseline-{index}")
                observed_env = baseline_env.copy()
                observed_env["HOME"] = str(self.directory / f"observed-{index}")
                observed_env["CLAUDE_DISCOVERY_TRACE"] = str(self.directory / f"hook-{index}.jsonl")
                command = [sys.executable, "-I", str(HOOKS / hook), *args]
                baseline = subprocess.run(command, input=raw, capture_output=True, env=baseline_env, timeout=10)
                probe = subprocess.run([sys.executable, "-I", str(PROBE)], input=raw,
                                       capture_output=True, env=observed_env, timeout=10)
                observed = subprocess.run(command, input=raw, capture_output=True, env=observed_env, timeout=10)
                self.assert_quiet_success(probe)
                self.assertEqual(observed.returncode, baseline.returncode)
                self.assertEqual(observed.stdout, baseline.stdout)
                self.assertEqual(observed.stderr, baseline.stderr)


if __name__ == "__main__":
    unittest.main()
