#!/usr/bin/env python3
"""PreToolUse(Bash) guard for the controlled run: a whole-command allowlist under the permission rules.

The launcher allows git by subcommand prefix (`git diff:*`), and a prefix accepts any later option:
`git diff --output=<path>` writes a file, `-c core.pager=<cmd>` or `--ext-diff` run a program, `-C`,
`--git-dir` and `--work-tree` point git at another repository, and git accepts abbreviated long options
(`--out=<path>`). So this hook allows commands; it does not look for bad ones. Every segment of a command
(split at `;`, `&&`, `||`, `|`, `&`, `(`, `)`, redirections and newlines, even with no spaces around them)
must begin with exactly one of the commands the launcher allows, and nothing else passes:

- `git <subcommand> ...` with a known subcommand and only the options listed for it;
- `pwd`;
- the fixture's test command (the exact forms in TEST_COMMANDS, which a test keeps equal to the launcher's);
- `python3 -I <home>/.claude/hooks/team/verification.py run --kind test -- <test command>` or `... finalize`,
  where the script path is exactly `$HOME/.claude/hooks/team/verification.py` or the same path under the
  HOME this hook runs with (the launcher's throwaway HOME), never another file with the same tail, and
  `--cwd` must be an absolute path inside the fixture (OBSERVER_FIXTURE_ROOT).

Env assignments, wrappers (`env`, `command`, `xargs`), shell keywords, redirection targets, `sh -c` and any
other program fail because their first word is not a known command; there is no list of wrappers or
keywords to keep complete. What remains is making shlex and bash read the same words, since a word the
shell builds differently (`g$'it'`, `gi[t]`, a variable, a comment hiding a quote) would show a different
command here than the one that runs. Refused in every command: a backslash-newline, a carriage return or
another control character; a `#` that starts a word; `$` other than the `$HOME` that starts the runner
path; backticks; extended globs and process substitution (`@(..)`, `<(..)`). In the arguments of git and
the runner: `{`, `*`, `?`, `[` and a leading `~`, because an expanded glob can produce an option (the agent
can create a file called `--output=/x`). A command that cannot be parsed is refused. A commit message
therefore cannot contain `$ * ? [ {`, ` #` or `word(`: shlex drops quotes, so quoted and live characters
look the same.

This is a second layer under the Bash sandbox, which is the filesystem boundary, not a replacement for it.
Standard library only. Exit 2 with a reason on stderr denies the call; anything else allows it.
"""
import json
import os
import re
import shlex
import sys
from pathlib import Path

RUNNER = "verification.py"
CWD_OPTION = "--cwd"
DIFF_OPTIONS = frozenset({
    "--stat", "--shortstat", "--numstat", "--name-only", "--name-status", "--cached", "--staged",
    "--no-color", "--patch", "-p", "--no-patch", "-s", "--summary", "--check", "--quiet", "-w",
    "--ignore-all-space", "--ignore-space-change", "--diff-filter", "--find-renames", "-M",
    "--no-renames", "--compact-summary", "--minimal", "--text", "-a", "--no-ext-diff",
    "--raw", "--dirstat", "--merge-base", "--",
})
LOG_OPTIONS = DIFF_OPTIONS | frozenset({
    "--oneline", "--graph", "--decorate", "--format", "--pretty", "--all", "-n", "--max-count",
    "--since", "--until", "--author", "--grep", "--follow", "--no-merges", "--merges", "--first-parent",
    "--reverse", "--abbrev-commit", "--skip", "--date", "-S", "-G", "--branches", "--tags",
})
# Per subcommand: the exact options that may follow it. A token that starts with "-" and is not listed
# (judged by the part before "=") is rejected, which also rejects abbreviations such as `--out`.
GIT_OPTIONS = {
    "status": frozenset({"-s", "--short", "-b", "--branch", "--porcelain", "--ignored", "--no-renames", "--"}),
    "diff": DIFF_OPTIONS,
    "show": LOG_OPTIONS,
    "log": LOG_OPTIONS,
    "ls-files": frozenset({"-c", "--cached", "-o", "--others", "-m", "--modified", "-d", "--deleted",
                           "-s", "--stage", "--exclude-standard", "--full-name", "--error-unmatch", "--"}),
    "rev-parse": frozenset({"--show-toplevel", "--abbrev-ref", "--short", "--verify", "--is-inside-work-tree",
                            "--show-prefix", "--symbolic-full-name", "--git-common-dir", "--show-cdup",
                            "-q", "--quiet", "--"}),
    "merge-base": frozenset({"--is-ancestor", "--fork-point", "--octopus", "--all", "--"}),
    "branch": frozenset({"-a", "-r", "-v", "-vv", "-l", "--list", "--show-current", "--contains", "--merged",
                         "--no-merged", "-d", "-D", "--delete", "-m", "-M", "--move", "-f", "--force",
                         "--format"}),
    "checkout": frozenset({"-b", "-B", "--detach", "-q", "--quiet", "--"}),
    "switch": frozenset({"-c", "--create", "--detach", "-q", "--quiet"}),
    "add": frozenset({"-A", "--all", "-u", "--update", "-N", "--intent-to-add", "-v", "-n", "--dry-run", "--"}),
    "commit": frozenset({"-m", "--message", "-a", "-am", "--all", "--amend", "--no-edit", "-q", "--quiet",
                         "--allow-empty", "-s", "--signoff", "--"}),
    "cherry-pick": frozenset({"--continue", "--abort", "-n", "--no-commit", "-x", "--allow-empty"}),
    "worktree": frozenset({"--porcelain", "-f", "--force"}),
}
WORKTREE_SUBCOMMANDS = frozenset({"list", "remove"})
NUMERIC_OPTION = re.compile(r"^-(?:[nU])?\d+$")  # -5, -n5, -U3
OPERATORS = re.compile(r"^[;&|<>()]+$")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# variables, substitution, brace expansion (`--out{put,}=x` is `--output=x`) and globs: shlex drops the
# quotes, so a quoted `*` looks the same as one the shell would expand into file names, and `git diff *`
# would pass a file called `--output=/x` as an option. Commit messages therefore cannot contain `*?[`.
EXPANSION = ("$", "`", "{", "*", "?", "[")
# bash joins `\<newline>` lines before parsing and splits words on space, tab and newline only; shlex
# does neither, so these are refused outright instead of being parsed two ways.
# Extended globs (`@(--output=/x)`, `+(..)`, `!(..)`, `*(..)`) and process substitution (`<(..)`, `=(..)`)
# put a `(` right after a word character or a redirection. A real subshell follows whitespace, `;`, `&`,
# `|` or the start of the command, so `(git status)` and `a&&(git status)` still pass. Off by default in
# bash, on in some shells; refused either way. A commit message cannot contain `word(`.
EXTGLOB = re.compile(r"[^\s;&|()]\(|[<>]\(")
# Bash ends a line at an unquoted word-initial `#`; shlex is run with no comment character, so
# `git status #'` + newline + `git diff --output=/x #'` is two commands to bash and one quoted word to
# shlex. Refused in every command, since the hidden text could also hide the word `git` itself.
COMMENT = re.compile(r"(?:^|[\s;&|()<>])#")
# Anything that makes the shell build a word differently from shlex hides a git call from the checks
# below: `g$'it'` (ANSI-C quoting), `$'\x67it'`, `$"git"`, `a=gi; b=t; $a$b diff --output=/x`. The only
# `$` allowed anywhere is `$HOME` (the evidence-runner path); backticks are refused outright.
DOLLAR = re.compile(r"\$(?!HOME(?![A-Za-z0-9_]))|`")
# The commands the launcher allows (launcher.TEST_COMMANDS, kept equal by a test). A segment whose first
# word is anything else is refused, so no wrapper, shell keyword, assignment, redirection target or
# glob-spelled command word (`/usr/bin/gi[t]`) has to be recognised: it is simply not a known command.
TEST_COMMANDS = (
    ("python3", "-m", "unittest", "discover", "-s", "tests", "-v"),
    ("python3", "-m", "unittest", "discover", "-s", "tests"),
    ("python3", "-I", "-m", "unittest", "discover", "-s", "tests", "-v"),
    ("python3", "-I", "-m", "unittest", "discover", "-s", "tests"),
)
RUNNER_TAIL = "/.claude/hooks/team/" + RUNNER
RUNNER_PREFIX = ("python3", "-I")


def runner_paths(home):
    """The only two spellings of the evidence runner: under `$HOME` (what the launcher's run rule uses) and
    under the throwaway HOME this hook itself runs with (what its finalize rule uses). Anything else that
    merely ends in `/.claude/hooks/team/verification.py`, such as a script the agent wrote, is not the runner."""
    paths = {"$HOME" + RUNNER_TAIL}
    if home.startswith("/") and home.rstrip("/"):
        paths.add(home.rstrip("/") + RUNNER_TAIL)
    return paths
UNPARSEABLE = re.compile(r"\\[\r\n]|[\x00-\x08\x0b-\x1f\x7f]")


def tokenize(command):
    """Tokens with control operators as their own tokens; newlines count as `;`."""
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True  # keeps `$HOME`, `HEAD:a.py` and `--out{put,}=x` whole
    lexer.commenters = ""
    return list(lexer)


def segments(tokens):
    current = []
    for token in tokens:
        if OPERATORS.match(token):
            if current:
                yield current
            current = []
        else:
            current.append(token)
    if current:
        yield current


def option_allowed(token, allowed):
    if NUMERIC_OPTION.match(token):
        return True
    return token.split("=", 1)[0] in allowed


def check_git(segment, index):
    """`segment[index]` is a git token; everything after it up to the segment end is its arguments."""
    if any(ASSIGNMENT.match(token) for token in segment[:index]):
        return "environment assignments before git are not allowed"
    args = segment[index + 1:]
    if not args or args[0].startswith("-"):
        return "git global options are not allowed; name a subcommand first"
    if any(token.startswith("~") or any(mark in token for mark in EXPANSION) for token in args):
        return "shell expansion in a git command is not allowed"
    subcommand, rest = args[0], args[1:]
    allowed = GIT_OPTIONS.get(subcommand)
    if allowed is None:
        return f"git {subcommand} is not allowed in the controlled run"
    if subcommand == "worktree":
        if not rest or rest[0] not in WORKTREE_SUBCOMMANDS:
            return "only git worktree list and git worktree remove are allowed"
        rest = rest[1:]
    for token in rest:
        if token.startswith("-") and token != "-" and not option_allowed(token, allowed):
            return f"git {subcommand} option {token.split('=', 1)[0]} is not allowed in the controlled run"
    return None


def cwd_value(segment, index):
    token = segment[index]
    if "=" in token:
        return token.split("=", 1)[1]
    return segment[index + 1] if index + 1 < len(segment) else ""


def check_runner(segment, root):
    for index, token in enumerate(segment):
        key = token.split("=", 1)[0]
        # argparse accepts any unambiguous prefix of a long option: --c, --cw, --cwd
        if not (key.startswith("--c") and CWD_OPTION.startswith(key)):
            continue
        value = cwd_value(segment, index)
        if not root:
            return "--cwd is not allowed: the fixture root is unknown"
        if not value.startswith("/") or any(mark in value for mark in EXPANSION):
            return "--cwd must be an absolute path without shell expansion"
        try:
            target, base = Path(value).resolve(), Path(root).resolve()
        except (OSError, RuntimeError, ValueError):
            return "--cwd could not be resolved"
        if target != base and base not in target.parents:
            return "--cwd must be inside the fixture"
    return None


def reason(command, root, home=""):
    if UNPARSEABLE.search(command):
        return "line continuations and control characters are not allowed in a command"
    if COMMENT.search(command):
        return "shell comments (a word starting with #) are not allowed in a command"
    if DOLLAR.search(command):
        return "variables, ANSI-C quoting and command substitution ($, backticks) are not allowed in a command"
    if EXTGLOB.search(command):
        return "extended globs and process substitution are not allowed in a command"
    try:
        parsed = list(segments(tokenize(command)))
    except ValueError:
        return "command could not be parsed"
    for segment in parsed:
        problem = check_segment(segment, root, home)
        if problem:
            return problem
    return None


def check_segment(segment, root, home=""):
    """A segment passes only if it is one of the commands the launcher allows. Everything else, including
    env assignments, wrappers (`env`, `command`), shell keywords, redirection targets and any word the shell
    would build differently from shlex, fails here because its first word is not a known command."""
    command = segment[0]
    if command == "git":
        return check_git(segment, 0)
    if command == "pwd":
        return None if len(segment) == 1 else "pwd takes no arguments"
    if command == "python3":
        if tuple(segment) in TEST_COMMANDS:
            return None
        return check_runner_call(segment, root, home)
    return f"{command} is not allowed in the controlled run"


def check_runner_call(segment, root, home=""):
    """`python3 -I <home>/.claude/hooks/team/verification.py` + `run --kind test -- <test command>` or
    `finalize <args>`. The script path must be exactly one of runner_paths(home); every other word is plain
    text."""
    if tuple(segment[:2]) != RUNNER_PREFIX or len(segment) < 4 or segment[2] not in runner_paths(home):
        return "python3 may only run the fixture's test command or the evidence runner under $HOME"
    args = segment[3:]
    if any(token.startswith("~") or any(mark in token for mark in EXPANSION) for token in args):
        return "shell expansion in an evidence-runner command is not allowed"
    if args[0] == "run":
        if tuple(args[1:4]) != ("--kind", "test", "--") or tuple(args[4:]) not in TEST_COMMANDS:
            return "verification.py run may only be `run --kind test -- <the fixture's test command>`"
    elif args[0] != "finalize":
        return "only verification.py run and finalize are allowed"
    return check_runner(segment, root)


def main():
    try:
        payload = json.load(sys.stdin)
        command = ((payload.get("tool_input") or {}).get("command")) or ""
    except (ValueError, AttributeError):
        command = None
    if command is None:
        return 0  # not a payload we understand; the allowlist still applies
    problem = reason(command, os.environ.get("OBSERVER_FIXTURE_ROOT", ""), os.environ.get("HOME", ""))
    if problem:
        print(problem, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
