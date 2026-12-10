#!/usr/bin/env python3
"""Tests for tools/task_state.py (event-sourced task state & crash-resilient checkpoints)."""
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOOL = os.path.join(REPO, "tools", "task_state.py")


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True)


def init_git_repo(path):
    subprocess.run(["git", "init", path], check=True, capture_output=True, text=True)
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("hello\n")
    git(path, "add", "README.md")
    git(path, "commit", "-m", "init")


def run_tool(args, state_dir):
    return subprocess.run(
        [sys.executable, "-I", TOOL, *args],
        capture_output=True,
        text=True,
        env={**os.environ, "DD_TASK_STATE_DIR": state_dir},
    )


class TestTaskState(unittest.TestCase):
    def test_init_tasks_checkpoint_and_resume_across_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            wt = os.path.join(tmp, "wt-builder")
            state_dir = os.path.join(tmp, "state")
            init_git_repo(repo)
            git(repo, "worktree", "add", "-b", "feat/step-1", wt)

            # Initialize run from main repo
            r = run_tool(["init", "--project", repo, "--goal", "Build UART controller", "--plan", "docs/plans/uart.md"], state_dir)
            self.assertEqual(r.returncode, 0, r.stderr)

            # Create tasks from worktree — must share same state stream
            c1 = run_tool(["task", "create", "--project", wt, "--id", "step-1", "--title", "TX state machine", "--owner", "feature-builder", "--files", "src/tx.rs"], state_dir)
            self.assertEqual(c1.returncode, 0, c1.stderr)

            # Duplicate task id rejected
            dup = run_tool(["task", "create", "--project", repo, "--id", "step-1", "--title", "Duplicate"], state_dir)
            self.assertEqual(dup.returncode, 1)
            self.assertIn("already exists", dup.stderr)

            # Block then unblock & complete with commit + evidence
            b1 = run_tool(["task", "update", "--project", wt, "--id", "step-1", "--status", "blocked", "--blocked-reason", "missing clock spec"], state_dir)
            self.assertEqual(b1.returncode, 0, b1.stderr)
            d1 = run_tool(["task", "update", "--project", repo, "--id", "step-1", "--status", "done", "--commit", "abcdef123456", "--evidence", "0123456789abcdef0123456789abcdef", "--note", "verified"], state_dir)
            self.assertEqual(d1.returncode, 0, d1.stderr)

            # Save checkpoint
            cp = run_tool(["checkpoint", "--project", repo, "--summary", "Step 1 integrated", "--next", "Start step-2 RX state machine"], state_dir)
            self.assertEqual(cp.returncode, 0, cp.stderr)

            # Resume from main repo and worktree must match
            res_json = run_tool(["resume", "--project", wt, "--json"], state_dir)
            self.assertEqual(res_json.returncode, 0, res_json.stderr)
            folded = json.loads(res_json.stdout)
            self.assertEqual(folded["goal"], "Build UART controller")
            self.assertEqual(len(folded["tasks"]), 1)
            t = folded["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertIsNone(t["blocked_reason"])
            self.assertEqual(t["commits"], ["abcdef123456"])
            self.assertEqual(folded["latest_checkpoint"]["next_step"], "Start step-2 RX state machine")

            # Human-readable resume text
            res_txt = run_tool(["resume", "--project", repo], state_dir)
            self.assertEqual(res_txt.returncode, 0)
            self.assertIn("Build UART controller", res_txt.stdout)
            self.assertIn("Start step-2 RX state machine", res_txt.stdout)

            # Repo worktree must remain completely clean (state lives outside repo)
            self.assertEqual(git(repo, "status", "--porcelain").stdout.strip(), "")

    def test_concurrent_updates_and_corrupt_event_tolerance(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            state_dir = os.path.join(tmp, "state")
            init_git_repo(repo)
            self.assertEqual(run_tool(["task", "create", "--project", repo, "--id", "t1", "--title", "Concurrent"], state_dir).returncode, 0)

            def add_note(i):
                return run_tool(["task", "update", "--project", repo, "--id", "t1", "--note", f"note-{i}"], state_dir).returncode

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                codes = list(pool.map(add_note, range(12)))
            self.assertEqual(codes, [0] * 12)

            # Inject a corrupt event file and verify resume skips it gracefully
            project_dirs = [os.path.join(state_dir, d) for d in os.listdir(state_dir)]
            events_dir = os.path.join(project_dirs[0], "events")
            with open(os.path.join(events_dir, "99999999999999999999-corrupt.json"), "w", encoding="utf-8") as f:
                f.write("{broken json")

            res = run_tool(["resume", "--project", repo, "--json"], state_dir)
            self.assertEqual(res.returncode, 0, res.stderr)
            folded = json.loads(res.stdout)
            self.assertEqual(len(folded["tasks"][0]["notes"]), 12)
            self.assertEqual(folded["skipped_corrupt"], 1)


if __name__ == "__main__":
    unittest.main()
