import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import command_guard  # noqa: E402

GUARD = Path(command_guard.__file__)


class GitOptionTest(unittest.TestCase):
    def test_options_that_write_or_run_programs_are_rejected(self):
        for command in (
            "git diff --output=/tmp/x", "git diff --output /tmp/x", "git log -o /tmp/x", "git diff -o/tmp/x",
            "git diff --ext-diff", "git diff --no-index /a /b", "git -c core.pager=sh log",
            "git -ccore.pager=sh log", "git -C /elsewhere status", "git --git-dir=/x status",
            "git --work-tree /x status", "git status --upload-pack=sh", "git commit --no-verify -m x",
            "git branch -c a b --output=/x", "git diff HEAD~1 --output=/tmp/x",
            "git status && git diff --output=/tmp/x", "/usr/bin/git diff --output=/tmp/x",
            "git cherry-pick --exec=sh abc", "git log --textconv", "git log --open-files-in-pager=sh",
        ):
            self.assertTrue(command_guard.reason(command, ""), command)

    def test_ordinary_git_use_passes(self):
        for command in (
            "git status", "git diff", "git diff --stat main...HEAD", "git log --oneline -5", "git show HEAD:a.py",
            "git add -A", 'git commit -m "fix -c handling"', "git checkout -b feature/x", "git branch -a",
            "git worktree list", "git worktree remove .claude/worktrees/a", "git rev-parse --show-toplevel",
            "git diff --name-only", "git log -p -n 3", "git merge-base main HEAD",
            "python3 -m unittest discover -s tests -v", "pwd",
        ):
            self.assertIsNone(command_guard.reason(command, ""), command)

    def test_unparsable_git_command_is_rejected(self):
        self.assertTrue(command_guard.reason("git commit -m 'unterminated", ""))


class RunnerCwdTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "fixture"
        (self.root / "wt").mkdir(parents=True)
        self.runner = "python3 -I /h/.claude/hooks/team/verification.py"

    def test_cwd_inside_the_fixture_passes(self):
        for target in (self.root, self.root / "wt", self.root / "wt" / "new"):
            self.assertIsNone(command_guard.reason(f"{self.runner} finalize --cwd {target}", str(self.root)))
            self.assertIsNone(command_guard.reason(f"{self.runner} finalize --cwd={target}", str(self.root)))

    def test_cwd_outside_the_fixture_is_rejected(self):
        for target in (self.root.parent, "/tmp", "/", "~", str(self.root / ".." / "x"), str(self.root) + "-other"):
            for form in ("--cwd {}", "--cwd={}"):
                command = f"{self.runner} finalize " + form.format(target)
                self.assertTrue(command_guard.reason(command, str(self.root)), command)

    def test_cwd_is_rejected_when_the_root_is_unknown_or_the_value_missing(self):
        self.assertTrue(command_guard.reason(f"{self.runner} finalize --cwd /tmp/x", ""))
        self.assertTrue(command_guard.reason(f"{self.runner} finalize --cwd", str(self.root)))

    def test_runner_without_cwd_passes(self):
        self.assertIsNone(command_guard.reason(f"{self.runner} finalize --evidence abc", str(self.root)))


class HookProtocolTest(unittest.TestCase):
    def run_guard(self, stdin):
        env = {**os.environ, "OBSERVER_FIXTURE_ROOT": "/nonexistent-root"}
        return subprocess.run([sys.executable, "-I", str(GUARD)], input=stdin, capture_output=True,
                              text=True, env=env)

    def test_denial_is_exit_two_with_a_reason(self):
        result = self.run_guard(json.dumps({"tool_input": {"command": "git diff --output=/tmp/x"}}))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--output", result.stderr)

    def test_allowed_command_and_unreadable_payload_exit_zero(self):
        self.assertEqual(self.run_guard(json.dumps({"tool_input": {"command": "git status"}})).returncode, 0)
        self.assertEqual(self.run_guard("not json").returncode, 0)
        self.assertEqual(self.run_guard(json.dumps({"tool_input": {}})).returncode, 0)


if __name__ == "__main__":
    unittest.main()
