#!/usr/bin/env python3
"""Tests for Antigravity (agy) hook adapters, role tracking, read-only guard, and evidence gate."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
AGY_HOOKS = os.path.join(REPO, "agy-plugin", "hooks")
SHARED_HOOKS = os.path.join(REPO, "hooks")


def run_hook(script_name, payload, args=None, env=None):
    cmd = [sys.executable, "-I", os.path.join(AGY_HOOKS, script_name)] + (args or [])
    merged_env = {**os.environ, **(env or {})}
    proc = subprocess.run(
        cmd,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=merged_env,
        cwd=os.path.join(REPO, "agy-plugin"),
    )
    return proc, json.loads(proc.stdout) if proc.stdout.strip() else {}


class TestAgyHooks(unittest.TestCase):
    def test_live_key_guard_denies_sk_live(self):
        proc, out = run_hook("agy_live_key_guard.py", {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "write_file", "args": {"Content": "STRIPE=sk_live_1234567890abcdef"}},
        })
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(out.get("decision"), "deny")

    def test_live_key_guard_allows_sk_test(self):
        proc, out = run_hook("agy_live_key_guard.py", {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "write_file", "args": {"Content": "STRIPE=sk_test_1234567890abcdef"}},
        })
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(out.get("decision"), "allow")

    def test_locked_test_guard_denies_locked_path_globs_and_hardened_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            for args in [
                {"Path": os.path.join(tmp, "abc", "tests", "test_secret.py")},
                {"CommandLine": "cat $AGY_LOCKED_TESTS_DIR/manifest.json"},
                {"CommandLine": "python3 locked_tests.py init"},
                {"CommandLine": "cat ~/.config/development-department/lock*/manifest.json"},
                {"CommandLine": "ls /var/lib/dd-locked"},
            ]:
                proc, out = run_hook(
                    "agy_locked_test_guard.py",
                    {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": args}},
                    env={"AGY_LOCKED_TESTS_DIR": tmp},
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(out.get("decision"), "deny", msg=f"failed to deny {args}")

    def test_readonly_guard_tracks_role_and_blocks_writes_only_in_readonly_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGY_ROLE_STATE_DIR": tmp}
            # Parent invokes code-reviewer and feature-builder
            run_hook("agy_readonly_guard.py", {
                "hookEventName": "PreToolUse",
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "code-reviewer", "Prompt": "Review diff ABC"}},
            }, env=env)
            run_hook("agy_readonly_guard.py", {
                "hookEventName": "PreToolUse",
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "feature-builder", "Prompt": "Implement step 1"}},
            }, env=env)

            rev_tx = os.path.join(tmp, "rev.jsonl")
            with open(rev_tx, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": "content=Review diff ABC"}) + "\n")
            bld_tx = os.path.join(tmp, "bld.jsonl")
            with open(bld_tx, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": "content=Implement step 1"}) + "\n")

            # code-reviewer blocked on write command, allowed on git diff
            _, out_deny = run_hook("agy_readonly_guard.py", {
                "hookEventName": "PreToolUse",
                "conversationId": "child-rev",
                "rootConversationId": "root-1",
                "transcriptPath": rev_tx,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf build"}},
            }, env=env)
            self.assertEqual(out_deny.get("decision"), "deny")

            _, out_allow = run_hook("agy_readonly_guard.py", {
                "hookEventName": "PreToolUse",
                "conversationId": "child-rev",
                "rootConversationId": "root-1",
                "transcriptPath": rev_tx,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git diff HEAD~1"}},
            }, env=env)
            self.assertEqual(out_allow.get("decision"), "allow")

            # feature-builder allowed to run rm
            _, out_bld = run_hook("agy_readonly_guard.py", {
                "hookEventName": "PreToolUse",
                "conversationId": "child-bld",
                "rootConversationId": "root-1",
                "transcriptPath": bld_tx,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf build"}},
            }, env=env)
            self.assertEqual(out_bld.get("decision"), "allow")

    def test_evidence_gate_enforces_evidence_on_coding_subagent_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            evidence_dir = os.path.join(tmp, "evidence")
            role_dir = os.path.join(tmp, "roles")
            subprocess.run(["git", "init", repo], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "T"], check=True)
            with open(os.path.join(repo, "x.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            subprocess.run(["git", "-C", repo, "add", "x.py"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-m", "init"], check=True, capture_output=True)

            env = {"AGY_ROLE_STATE_DIR": role_dir, "CLAUDE_TEAM_EVIDENCE_DIR": evidence_dir}
            run_hook("agy_readonly_guard.py", {
                "hookEventName": "PreToolUse",
                "conversationId": "root-ev",
                "rootConversationId": "root-ev",
                "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "feature-builder", "Prompt": "Build feature Z"}},
            }, env=env)

            tx = os.path.join(tmp, "bld.jsonl")
            with open(tx, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": "Build feature Z"}) + "\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "content": "All tests passed!"}) + "\n")

            # Prose-only claim should be rejected (decision: continue)
            _, out_reject = run_hook("agy_evidence_gate.py", {
                "hookEventName": "Stop",
                "conversationId": "child-ev",
                "rootConversationId": "root-ev",
                "transcriptPath": tx,
                "terminationReason": "NO_TOOL_CALL",
            }, env=env)
            self.assertEqual(out_reject.get("decision"), "continue")

            # Generate real evidence and verify gate allows stop
            ev = subprocess.run(
                [sys.executable, "-I", os.path.join(SHARED_HOOKS, "verification.py"),
                 "run", "--cwd", repo, "--kind", "test", "--", sys.executable, "-c", "print('ok')"],
                capture_output=True, text=True, env={**os.environ, **env}, check=True,
            )
            ev_id = [ln.split(": ")[1].split()[0] for ln in ev.stdout.splitlines() if ln.startswith("EVIDENCE:")][0]
            with open(tx, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "content": f"Done.\nEVIDENCE: {ev_id}\nWORKTREE: {repo}",
                }) + "\n")

            _, out_pass = run_hook("agy_evidence_gate.py", {
                "hookEventName": "Stop",
                "conversationId": "child-ev",
                "rootConversationId": "root-ev",
                "transcriptPath": tx,
                "terminationReason": "NO_TOOL_CALL",
            }, env=env)
            self.assertEqual(out_pass, {})

    def test_team_loop_continues_on_in_progress_and_resets_on_invocation_zero(self):
        with tempfile.TemporaryDirectory() as state_dir:
            env = {"TEAM_LOOP_STATE_DIR": state_dir}
            transcript = os.path.join(state_dir, "transcript.jsonl")
            with open(transcript, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "content": "Working on step 1.\nSTATUS: IN PROGRESS - next: run unit tests",
                }) + "\n")

            proc, out = run_hook("agy_team_loop.py", {
                "hookEventName": "Stop",
                "conversationId": "conv-1",
                "rootConversationId": "conv-1",
                "transcriptPath": transcript,
                "terminationReason": "NO_TOOL_CALL",
            }, args=["stop"], env=env)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "continue")
            self.assertIn("run unit tests", out.get("reason", ""))

            # invocationNum == 1 should NOT reset state
            run_hook("agy_team_loop.py", {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-1",
                "rootConversationId": "conv-1",
                "invocationNum": 1,
            }, args=["reset"], env=env)
            self.assertTrue(os.path.exists(os.path.join(state_dir, "conv-1.json")))

            # invocationNum == 0 SHOULD reset state
            run_hook("agy_team_loop.py", {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-1",
                "rootConversationId": "conv-1",
                "invocationNum": 0,
            }, args=["reset"], env=env)
            self.assertFalse(os.path.exists(os.path.join(state_dir, "conv-1.json")))


if __name__ == "__main__":
    unittest.main()
