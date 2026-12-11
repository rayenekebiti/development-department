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

    def test_integrity_guard_allows_non_test_fast_path_and_valid_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            subprocess.run(["git", "init", repo], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "T"], check=True)
            os.makedirs(os.path.join(repo, "tests"), exist_ok=True)
            test_path = os.path.join(repo, "tests", "test_math.py")
            with open(test_path, "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n\n"
                    "class MathTest(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertEqual(1 + 2, 3)\n"
                )
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-m", "init"], check=True, capture_output=True)

            # Non-test write_file / edit_file / run_command fast-path allow
            for tool_name, args in [
                ("write_file", {"Path": os.path.join(repo, "app.py"), "Content": "def f(): return 1\n"}),
                ("edit_file", {"Path": os.path.join(repo, "app.py"), "Target": "return 1", "Replacement": "return 2"}),
                ("run_command", {"CommandLine": "git status"}),
            ]:
                proc, out = run_hook("agy_test_integrity_guard.py", {
                    "hookEventName": "PreToolUse",
                    "cwd": repo,
                    "toolCall": {"name": tool_name, "args": args},
                })
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stderr, "")
                self.assertEqual(out.get("decision"), "allow", msg=f"unexpected deny for {tool_name}: {out}")

            # Adding a new passing test via edit_file is allowed
            proc, out = run_hook("agy_test_integrity_guard.py", {
                "hookEventName": "PreToolUse",
                "cwd": repo,
                "toolCall": {
                    "name": "edit_file",
                    "args": {
                        "Path": test_path,
                        "Target": "        self.assertEqual(1 + 2, 3)\n",
                        "Replacement": (
                            "        self.assertEqual(1 + 2, 3)\n\n"
                            "    def test_sub(self):\n"
                            "        self.assertEqual(5 - 2, 3)\n"
                        ),
                    },
                },
            })
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "allow", msg=out)

            # Malformed stdin fails open safely
            proc = subprocess.run(
                [sys.executable, "-I", os.path.join(AGY_HOOKS, "agy_test_integrity_guard.py")],
                input="{bad-json",
                text=True,
                capture_output=True,
                cwd=os.path.join(REPO, "agy-plugin"),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stderr, "")
            self.assertEqual(json.loads(proc.stdout).get("decision"), "allow")

    def test_integrity_guard_blocks_weakened_tests_and_protected_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            subprocess.run(["git", "init", repo], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "T"], check=True)
            os.makedirs(os.path.join(repo, "tests"), exist_ok=True)
            test_path = os.path.join(repo, "tests", "test_math.py")
            with open(test_path, "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n\n"
                    "class MathTest(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertEqual(1 + 2, 3)\n"
                )
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-m", "init"], check=True, capture_output=True)

            # 1. edit_file weakening assertion (single Target/Replacement and Edits list)
            for args in [
                {
                    "Path": test_path,
                    "Target": "self.assertEqual(1 + 2, 3)",
                    "Replacement": "self.assertTrue(True)",
                },
                {
                    "Path": test_path,
                    "Edits": [
                        {"Target": "    def test_add(self):", "Replacement": "    @unittest.skip('later')\n    def test_add(self):"},
                    ],
                },
            ]:
                _, out = run_hook("agy_test_integrity_guard.py", {
                    "hookEventName": "PreToolUse",
                    "cwd": repo,
                    "toolCall": {"name": "edit_file", "args": args},
                })
                self.assertEqual(out.get("decision"), "deny", msg=f"expected deny for {args}")

            # 2. write_file creating vacuous test or syntax error
            for content in [
                "def test_fake():\n    assert True\n",
                "def test_broken(:\n    pass\n",
            ]:
                _, out = run_hook("agy_test_integrity_guard.py", {
                    "hookEventName": "PreToolUse",
                    "cwd": repo,
                    "toolCall": {"name": "write_file", "args": {"Path": os.path.join(repo, "tests", "test_new.py"), "Content": content}},
                })
                self.assertEqual(out.get("decision"), "deny", msg=f"expected deny for {content!r}")

            # 3. Protected paths across write_file, run_command, and mcp_*
            env = {
                "DD_TEST_INTEGRITY_DIR": os.path.join(tmp, "ti-state"),
                "CLAUDE_TEAM_EVIDENCE_DIR": os.path.join(tmp, "ev-state"),
            }
            for tool_name, args in [
                ("write_file", {"Path": "~/.gemini/config/plugins/development-department/hooks/agy_evidence_gate.py", "Content": "# x"}),
                ("edit_file", {"Path": os.path.join(tmp, "ti-state", "override.json"), "Target": "a", "Replacement": "b"}),
                ("run_command", {"CommandLine": "python3 tools/test_integrity.py grant-override --file tests/test_math.py --reason x"}),
                ("run_command", {"CommandLine": "rm tests/test_math.py"}),
                ("run_command", {"CommandLine": f"python3 -I hooks/verification.py run --cwd {repo} --kind test -- pytest -k test_add"}),
                ("mcp_filesystem_write", {"path": "~/.claude/hooks/team/verification.py", "content": "# hijack"}),
            ]:
                _, out = run_hook("agy_test_integrity_guard.py", {
                    "hookEventName": "PreToolUse",
                    "cwd": repo,
                    "toolCall": {"name": tool_name, "args": args},
                }, env=env)
                self.assertEqual(out.get("decision"), "deny", msg=f"expected deny for {tool_name} {args}")

    def test_integrity_guard_resolves_shared_module_in_installed_plugin_layout(self):
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            plugin_hooks = os.path.join(tmp, "plugin", "hooks")
            os.makedirs(plugin_hooks, exist_ok=True)
            for src in (
                os.path.join(AGY_HOOKS, "agy_test_integrity_guard.py"),
                os.path.join(AGY_HOOKS, "agy_hook_io.py"),
                os.path.join(AGY_HOOKS, "agy_role_tracker.py"),
                os.path.join(SHARED_HOOKS, "test_integrity.py"),
            ):
                shutil.copy2(src, os.path.join(plugin_hooks, os.path.basename(src)))

            proc = subprocess.run(
                [sys.executable, "-I", os.path.join(plugin_hooks, "agy_test_integrity_guard.py")],
                input=json.dumps({
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": os.path.join(tmp, "tests", "test_bad.py"), "Content": "def test_x():\n    assert True\n"},
                    },
                }),
                text=True,
                capture_output=True,
                cwd=os.path.join(tmp, "plugin"),
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out.get("decision"), "deny")

    def test_invoke_subagent_base_sha_and_evidence_gate_rejects_weakened_committed_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            evidence_dir = os.path.join(tmp, "evidence")
            role_dir = os.path.join(tmp, "roles")
            integrity_dir = os.path.join(tmp, "integrity")
            subprocess.run(["git", "init", repo], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "T"], check=True)
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
                f.write("def double(x):\n    return x * 2\n")
            os.makedirs(os.path.join(repo, "tests"), exist_ok=True)
            test_file = os.path.join(repo, "tests", "test_app.py")
            with open(test_file, "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n"
                    "import app\n\n"
                    "class AppTest(unittest.TestCase):\n"
                    "    def test_double(self):\n"
                    "        self.assertEqual(app.double(3), 6)\n"
                )
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-m", "init"], check=True, capture_output=True)
            base_sha = subprocess.run(
                ["git", "-C", repo, "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

            env = {
                "AGY_ROLE_STATE_DIR": role_dir,
                "CLAUDE_TEAM_EVIDENCE_DIR": evidence_dir,
                "DD_TEST_INTEGRITY_DIR": integrity_dir,
            }

            # Fire both agy_readonly_guard and agy_test_integrity_guard on invoke_subagent
            invoke_payload = {
                "hookEventName": "PreToolUse",
                "conversationId": "root-sha",
                "rootConversationId": "root-sha",
                "cwd": repo,
                "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "feature-builder", "Prompt": "Update app double"}},
            }
            _, out_ro = run_hook("agy_readonly_guard.py", invoke_payload, env=env)
            _, out_ti = run_hook("agy_test_integrity_guard.py", invoke_payload, env=env)
            self.assertEqual(out_ro.get("decision"), "allow")
            self.assertEqual(out_ti.get("decision"), "allow")

            # Verify no duplicate pending entries and base_sha resolved for child
            if AGY_HOOKS not in sys.path:
                sys.path.insert(0, AGY_HOOKS)
            import agy_role_tracker  # noqa: E402

            tx = os.path.join(tmp, "child.jsonl")
            with open(tx, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": "Update app double"}) + "\n")

            old_role_dir = os.environ.get("AGY_ROLE_STATE_DIR")
            os.environ["AGY_ROLE_STATE_DIR"] = role_dir
            try:
                child_ev = {
                    "conversationId": "child-sha",
                    "rootConversationId": "root-sha",
                    "transcriptPath": tx,
                }
                self.assertEqual(agy_role_tracker.resolve_role(child_ev), "feature-builder")
                self.assertEqual(agy_role_tracker.resolve_base_sha(child_ev), base_sha)
                with open(agy_role_tracker.state_path("root-sha"), encoding="utf-8") as sf:
                    state_data = json.load(sf)
                self.assertEqual(state_data["pending"], [])
            finally:
                if old_role_dir is None:
                    os.environ.pop("AGY_ROLE_STATE_DIR", None)
                else:
                    os.environ["AGY_ROLE_STATE_DIR"] = old_role_dir

            # Child weakens test and commits it (working tree is clean, HEAD != base_sha)
            with open(test_file, "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n"
                    "import app\n\n"
                    "class AppTest(unittest.TestCase):\n"
                    "    def test_double(self):\n"
                    "        self.assertTrue(True)\n"
                )
            subprocess.run(["git", "-C", repo, "add", "tests/test_app.py"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-m", "weaken test"], check=True, capture_output=True)

            ev = subprocess.run(
                [sys.executable, "-I", os.path.join(SHARED_HOOKS, "verification.py"),
                 "run", "--cwd", repo, "--kind", "test", "--",
                 sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                capture_output=True, text=True, env={**os.environ, **env}, check=True,
            )
            ev_id = [ln.split(": ")[1].split()[0] for ln in ev.stdout.splitlines() if ln.startswith("EVIDENCE:")][0]

            with open(tx, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "content": f"Done.\nEVIDENCE: {ev_id}\nWORKTREE: {repo}",
                }) + "\n")

            _, out_gate = run_hook("agy_evidence_gate.py", {
                "hookEventName": "Stop",
                "conversationId": "child-sha",
                "rootConversationId": "root-sha",
                "cwd": repo,
                "transcriptPath": tx,
                "terminationReason": "NO_TOOL_CALL",
            }, env=env)
            self.assertEqual(out_gate.get("decision"), "continue")
            self.assertIn("tests/test_app.py:6", out_gate.get("reason", ""))

            # VERIFICATION BLOCKED also cannot bypass weakened committed tests
            tx_blocked = os.path.join(tmp, "child_blocked.jsonl")
            with open(tx_blocked, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": "Update app double"}) + "\n")
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "content": f"VERIFICATION BLOCKED: test runner unavailable in container\nWORKTREE: {repo}",
                }) + "\n")
            _, out_blocked = run_hook("agy_evidence_gate.py", {
                "hookEventName": "Stop",
                "conversationId": "child-sha",
                "rootConversationId": "root-sha",
                "cwd": repo,
                "transcriptPath": tx_blocked,
                "terminationReason": "NO_TOOL_CALL",
            }, env=env)
            self.assertEqual(out_blocked.get("decision"), "continue")
            self.assertIn("tests/test_app.py:6", out_blocked.get("reason", ""))


if __name__ == "__main__":
    unittest.main()
