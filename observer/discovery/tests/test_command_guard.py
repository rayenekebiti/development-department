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
    def assertDenied(self, command, root=""):
        self.assertTrue(command_guard.reason(command, root), command)

    def test_options_that_write_or_run_programs_are_rejected(self):
        for command in (
            "git diff --output=/tmp/x", "git diff --output /tmp/x", "git log -o /tmp/x", "git diff -o/tmp/x",
            "git diff --ext-diff", "git diff --no-index /a /b", "git status --upload-pack=sh",
            "git commit --no-verify -m x", "git diff HEAD~1 --output=/tmp/x", "git cherry-pick --exec=sh abc",
            "git log --textconv", "git log --open-files-in-pager=sh", "git branch --edit-description",
        ):
            self.assertDenied(command)

    def test_global_options_before_the_subcommand_are_rejected(self):
        for command in (
            "git -c core.pager=sh log", "git -ccore.pager=sh log", "git -C /elsewhere status",
            "git --git-dir=/x status", "git --work-tree /x status", "git --exec-path=/x status",
            "git --no-pager log", "git -p log",
        ):
            self.assertDenied(command)

    def test_abbreviated_long_options_are_rejected(self):
        # git accepts any unambiguous prefix, so --out is --output; only exact listed options pass
        for command in ("git diff --out=/tmp/x", "git diff --out /tmp/x", "git diff --ext", "git log --no-ind"):
            self.assertDenied(command)

    def test_every_git_call_in_a_compound_command_is_checked(self):
        for command in (
            "git status && git diff --output=/tmp/x", "echo x;git diff --output=/tmp/x",
            "true&&git diff --output=/tmp/x", "(git diff --output=/tmp/x)", "git diff | git diff -O/tmp/x",
            "git add -A; git -c a=b commit", "echo a\ngit diff --output=/tmp/x",
            "echo a\r\ngit diff --output=/tmp/x", "/usr/bin/git diff --output=/tmp/x",
            'g""it diff --output=/tmp/x', "'git' diff --output=/tmp/x", "echo ok || git diff --output=/y",
        ):
            self.assertDenied(command)

    def test_environment_assignments_and_expansion_are_rejected(self):
        for command in (
            "GIT_EXTERNAL_DIFF=sh git diff", "GIT_PAGER=sh git log", "X=1 git status",
            "git diff $X", "git diff ${X}", "git diff $(echo --output=/tmp/x)", "git status `id`",
            "git diff ~/x", "git diff --out{put,}=/tmp/x", "git diff $'\\x2d\\x2doutput=/tmp/x'",
        ):
            self.assertDenied(command)

    def test_line_continuations_and_control_characters_are_rejected(self):
        # bash joins `\<newline>` before parsing, so `--out\<newline>put` is `--output`; shlex does not
        for command in (
            "git diff --out\\\nput=/tmp/x", "g\\\nit diff --output=/tmp/x", "git diff \\\n--output=/tmp/x",
            "git diff --out\\\r\nput=/tmp/x", "git diff\r--stat", "git diff\x0b--output=/tmp/x",
            "git diff\x00--stat", "python3 -m unittest discover -s tests\\\n -v",
        ):
            self.assertDenied(command)

    def test_globs_that_could_expand_into_an_option_are_rejected(self):
        # the agent can create a file named `--output=/tmp/x`; `*` or `[-]-output=...` would then pass it on
        for command in (
            "git diff *", "git add *", "git diff -- *", "git diff [-]-output=/tmp/x", "git diff --out*",
            "git diff ?-output=/tmp/x", "git commit -m * ", 'git commit -m "why?"', "git log --format=*",
        ):
            self.assertDenied(command)

    def test_words_the_shell_builds_differently_from_shlex_are_rejected(self):
        # none of these contains the text `git` as shlex reads it, but bash runs git with --output
        for command in (
            "g$'it' diff --output=/tmp/x", "$'\\x67it' diff --output=/tmp/x", 'g$"it" diff --output=/tmp/x',
            "a=gi; b=t; $a$b diff --output=/tmp/x", "X=git; $X diff --output=/tmp/x", "${X} diff",
            "/usr/bin/gi[t] diff --output=/tmp/x", "gi{t,} diff --output=/tmp/x", "gi? diff --output=/tmp/x",
            "/usr/bin/g* diff --output=/tmp/x", "env gi[t] diff --output=/tmp/x",
            "command /usr/bin/gi[t] diff --output=/tmp/x", "FOO=1 gi[t] diff --output=/tmp/x",
            "echo ok; gi[t] diff --output=/tmp/x", "echo `printf git` diff --output=/tmp/x",
        ):
            self.assertDenied(command)
        # `$HOME` stays allowed (it is the evidence-runner path); other commands may still use globs as arguments
        for command in ("ls *", "echo $HOME", 'python3 -I "$HOME"/x.py', "python3 -m unittest discover -s tests"):
            self.assertIsNone(command_guard.reason(command, ""), command)
        self.assertTrue(command_guard.reason("echo $HOMEX", ""))

    def test_comments_that_hide_a_command_from_the_parser_are_rejected(self):
        # bash: two commands, the quotes sit inside comments. shlex without comments: one quoted word.
        for command in (
            "git status #'\ngit diff --output=/tmp/x #'",
            "echo #'\ng\"\"it diff --output=/tmp/x #'",
            "git status # comment", "git status;# x", "(# x\ngit status)", "git diff #\"\ngit diff --output=/x #\"",
        ):
            self.assertDenied(command)
        # a # inside a word is not a comment, and quoted hashes next to a quote character are fine
        for command in ("git show HEAD#1", 'git commit -m "#1 fix"', "git diff a#b"):
            self.assertIsNone(command_guard.reason(command, ""), command)

    def test_extended_globs_and_process_substitution_are_rejected(self):
        for command in (
            "git diff @(--output=/tmp/x)", "git diff +(--output=/tmp/x)", "git diff !(a)", "git diff *(a)",
            "git diff ?(a)", "git diff --@(output)=/tmp/x", "git diff <(echo a)", "git diff >(cat)",
            "git diff =(echo a)", 'git commit -m "fix(x)"',
        ):
            self.assertDenied(command)

    def test_subshell_grouping_is_still_allowed(self):
        for command in ("(git status)", "echo a&&(git status)", "git status;(git diff --stat)",
                        "git status | (cat)"):
            self.assertIsNone(command_guard.reason(command, ""), command)

    def test_unknown_subcommands_are_rejected(self):
        for command in (
            "git reset HEAD~1", "git config core.pager sh", "git difftool", "git fetch", "git push",
            "git clean -fd", "git stash", "git worktree add ../x", "git worktree", "git archive HEAD",
            "git format-patch -o /tmp/x HEAD~1", "git submodule update", "git rebase -x sh main",
            "git bisect run sh", "git grep -O sh x", "git apply x.patch", "git",
        ):
            self.assertDenied(command)

    def test_ordinary_git_use_passes(self):
        for command in (
            "git status", "git diff", "git diff --stat main...HEAD", "git log --oneline -5", "git show HEAD:a.py",
            "git add -A", 'git commit -m "fix -c handling"', "git checkout -b feature/x", "git branch -a",
            "git worktree list", "git worktree remove .claude/worktrees/a", "git rev-parse --show-toplevel",
            "git diff --name-only", "git log -p -n 3", "git merge-base main HEAD", "git diff HEAD~1",
            "git diff -U3 -- a.py", "git status && git diff --stat", 'git commit -m "a;b"',
            'git commit -m "title\n\nbody"', "git diff --stat --no-color", "git log --format=%H -3",
            "python3 -m unittest discover -s tests -v", "pwd",
        ):
            self.assertIsNone(command_guard.reason(command, ""), command)

    def test_unparsable_command_is_rejected_only_when_it_mentions_git_or_the_runner(self):
        self.assertTrue(command_guard.reason("git commit -m 'unterminated", ""))
        self.assertTrue(command_guard.reason("python3 verification.py run 'x", ""))
        self.assertIsNone(command_guard.reason("python3 -m unittest 'x", ""))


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
            # argparse accepts any unambiguous prefix of --cwd, so --c and --cw count
            for form in ("--cwd {}", "--cwd={}", "--cw {}", "--c {}", "--cw={}"):
                command = f"{self.runner} finalize " + form.format(target)
                self.assertTrue(command_guard.reason(command, str(self.root)), command)

    def test_cwd_must_be_a_plain_absolute_path(self):
        # the shell would expand these before the runner sees them, so the hook cannot tell where they point
        for value in ("$HOME", "${HOME}", "~", "~/x", "relative", ".", "$(pwd)", "`pwd`", str(self.root) + "/$X",
                      str(self.root) + "/*", str(self.root.parent) + "/[f]ixture", str(self.root) + "/w?"):
            command = f"{self.runner} finalize --cwd {value}"
            self.assertTrue(command_guard.reason(command, str(self.root)), command)

    def test_runner_is_found_in_compound_commands_and_with_a_home_variable_path(self):
        self.assertTrue(command_guard.reason(f"echo a\n{self.runner} finalize --cwd /tmp", str(self.root)))
        self.assertTrue(command_guard.reason(f"true;{self.runner} finalize --cwd /tmp", str(self.root)))
        home_runner = 'python3 -I "$HOME"/.claude/hooks/team/verification.py'
        self.assertIsNone(command_guard.reason(f"{home_runner} finalize --cwd {self.root}", str(self.root)))
        self.assertTrue(command_guard.reason(f"{home_runner} finalize --cwd /tmp", str(self.root)))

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
