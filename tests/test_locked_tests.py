#!/usr/bin/env python3
"""Tests for locked_tests.py (standard + hardened modes) and Stop-hook verification."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
AGY_HOOKS = os.path.join(REPO, "agy-plugin", "hooks")
SHARED_HOOKS = os.path.join(REPO, "hooks")

sys.path.insert(0, AGY_HOOKS)
import locked_tests  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True)


def init_git_repo(path):
    subprocess.run(["git", "init", path], check=True, capture_output=True, text=True)
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")


class TestLockedTests(unittest.TestCase):
    def test_standard_mode_pass_fail_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as root:
            repo = os.path.join(root, "repo")
            src_tests = os.path.join(root, "src_tests")
            locked_dir = os.path.join(root, "locked_store")
            evidence_dir = os.path.join(root, "evidence")
            state_dir = os.path.join(root, "loop_state")
            os.makedirs(src_tests)

            init_git_repo(repo)
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
                f.write("def add(a, b):\n    return a - b\n")
            git(repo, "add", "app.py")
            git(repo, "commit", "-m", "buggy add")

            with open(os.path.join(src_tests, "test_hidden.py"), "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n"
                    "from app import add\n"
                    "class Hidden(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertEqual(add(2, 3), 5)\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n"
                )

            env = {
                **os.environ,
                "AGY_LOCKED_TESTS_DIR": locked_dir,
                "CLAUDE_TEAM_EVIDENCE_DIR": evidence_dir,
                "TEAM_LOOP_STATE_DIR": state_dir,
                "DD_LOCKED_RUNNER_CONFIG": os.path.join(root, "no-runner.json"),
            }

            init_proc = subprocess.run(
                [
                    sys.executable, "-I", os.path.join(AGY_HOOKS, "locked_tests.py"),
                    "init", "--project", repo, "--tests-dir", src_tests,
                    "--cmd", f"{sys.executable} -m unittest discover -s .locked-tests",
                ],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)

            ev = subprocess.run(
                [sys.executable, "-I", os.path.join(SHARED_HOOKS, "verification.py"),
                 "run", "--cwd", repo, "--kind", "test", "--", sys.executable, "-c", "print('ok')"],
                capture_output=True, text=True, env=env, check=True,
            )
            ev_id = [ln.split(": ")[1].split()[0] for ln in ev.stdout.splitlines() if ln.startswith("EVIDENCE:")][0]
            fin = subprocess.run(
                [sys.executable, "-I", os.path.join(SHARED_HOOKS, "verification.py"),
                 "finalize", "--cwd", repo, "--evidence", ev_id],
                capture_output=True, text=True, env=env, check=True,
            )
            fin_id = [ln.split(": ")[1].strip() for ln in fin.stdout.splitlines() if ln.startswith("FINALIZED:")][0]

            transcript = os.path.join(root, "transcript.jsonl")
            with open(transcript, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "content": f"FINALIZED: {fin_id}\nSTATUS: VERIFIED",
                }) + "\n")

            stop_fail = subprocess.run(
                [sys.executable, "-I", os.path.join(AGY_HOOKS, "agy_team_loop.py"), "stop"],
                input=json.dumps({
                    "hookEventName": "Stop",
                    "conversationId": "conv-locked",
                    "rootConversationId": "conv-locked",
                    "transcriptPath": transcript,
                    "cwd": repo,
                    "terminationReason": "NO_TOOL_CALL",
                }),
                capture_output=True, text=True, env=env, check=True,
            )
            out_fail = json.loads(stop_fail.stdout)
            self.assertEqual(out_fail.get("decision"), "continue")
            self.assertIn("Locked acceptance tests failed", out_fail.get("reason", ""))
            self.assertNotIn(locked_dir, out_fail.get("reason", ""))

            # Fix app.py, commit, re-finalize, and verify Stop hook allows completion
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
                f.write("def add(a, b):\n    return a + b\n")
            git(repo, "add", "app.py")
            git(repo, "commit", "-m", "fix add")

            ev2 = subprocess.run(
                [sys.executable, "-I", os.path.join(SHARED_HOOKS, "verification.py"),
                 "run", "--cwd", repo, "--kind", "test", "--", sys.executable, "-c", "print('ok')"],
                capture_output=True, text=True, env=env, check=True,
            )
            ev2_id = [ln.split(": ")[1].split()[0] for ln in ev2.stdout.splitlines() if ln.startswith("EVIDENCE:")][0]
            fin2 = subprocess.run(
                [sys.executable, "-I", os.path.join(SHARED_HOOKS, "verification.py"),
                 "finalize", "--cwd", repo, "--evidence", ev2_id],
                capture_output=True, text=True, env=env, check=True,
            )
            fin2_id = [ln.split(": ")[1].strip() for ln in fin2.stdout.splitlines() if ln.startswith("FINALIZED:")][0]

            with open(transcript, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "content": f"FINALIZED: {fin2_id}\nSTATUS: VERIFIED",
                }) + "\n")

            stop_pass = subprocess.run(
                [sys.executable, "-I", os.path.join(AGY_HOOKS, "agy_team_loop.py"), "stop"],
                input=json.dumps({
                    "hookEventName": "Stop",
                    "conversationId": "conv-locked",
                    "rootConversationId": "conv-locked",
                    "transcriptPath": transcript,
                    "cwd": repo,
                    "terminationReason": "NO_TOOL_CALL",
                }),
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertEqual(json.loads(stop_pass.stdout), {})

            # Tampering with standard locked tests must fail closed
            key = locked_tests.project_key(repo)
            tampered = os.path.join(locked_dir, key, "tests", "test_hidden.py")
            os.chmod(tampered, 0o600)
            with open(tampered, "a", encoding="utf-8") as f:
                f.write("# tampered\n")
            run_tampered = subprocess.run(
                [sys.executable, "-I", os.path.join(AGY_HOOKS, "locked_tests.py"), "run", "--cwd", repo],
                capture_output=True, text=True, env=env,
            )
            self.assertNotEqual(run_tampered.returncode, 0)
            self.assertIn("changed since registration", run_tampered.stderr)

    def test_hardened_runner_register_run_and_exit_only_feedback(self):
        with tempfile.TemporaryDirectory() as root:
            repo = os.path.join(root, "repo")
            src_tests = os.path.join(root, "src_tests")
            store = os.path.join(root, "hardened_store")
            evidence_dir = os.path.join(root, "evidence")
            cfg_path = os.path.join(root, "runner.json")
            os.makedirs(src_tests)
            os.makedirs(store, mode=0o700)

            runner_script = os.path.join(AGY_HOOKS, "dd_locked_runner.py")
            os.chmod(runner_script, 0o755)
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"runner": runner_script}, f)

            init_git_repo(repo)
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
                f.write("def mul(a, b):\n    return a + b\n")
            git(repo, "add", "app.py")
            git(repo, "commit", "-m", "buggy mul")

            with open(os.path.join(src_tests, "test_secret.py"), "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n"
                    "from app import mul\n"
                    "class Secret(unittest.TestCase):\n"
                    "    def test_mul(self):\n"
                    "        self.assertEqual(mul(3, 4), 12, 'TOP_SECRET_ASSERTION_MARKER')\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n"
                )

            env = {
                **os.environ,
                "AGY_LOCKED_TESTS_DIR": os.path.join(root, "unused_standard"),
                "DD_LOCKED_STORE": store,
                "DD_LOCKED_RUNNER_CONFIG": cfg_path,
                "CLAUDE_TEAM_EVIDENCE_DIR": evidence_dir,
            }

            reg = subprocess.run(
                [
                    sys.executable, "-I", os.path.join(AGY_HOOKS, "locked_tests.py"),
                    "init", "--mode", "hardened", "--project", repo, "--tests-dir", src_tests,
                    "--cmd", f"{sys.executable} -m unittest discover -s .locked-tests",
                ],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(reg.returncode, 0, reg.stderr)

            # Run on buggy code: must fail and NOT leak TOP_SECRET_ASSERTION_MARKER (default feedback=exit)
            fail_run = subprocess.run(
                [sys.executable, "-I", os.path.join(AGY_HOOKS, "locked_tests.py"), "run", "--cwd", repo],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(fail_run.returncode, 1)
            fail_data = json.loads(fail_run.stdout)
            self.assertFalse(fail_data["passed"])
            self.assertNotIn("TOP_SECRET_ASSERTION_MARKER", fail_run.stdout)

            # Fix mul and verify hardened run passes
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
                f.write("def mul(a, b):\n    return a * b\n")
            git(repo, "add", "app.py")
            git(repo, "commit", "-m", "fix mul")

            pass_run = subprocess.run(
                [sys.executable, "-I", os.path.join(AGY_HOOKS, "locked_tests.py"), "run", "--cwd", repo],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(pass_run.returncode, 0, pass_run.stderr)
            self.assertTrue(json.loads(pass_run.stdout)["passed"])


if __name__ == "__main__":
    unittest.main()
