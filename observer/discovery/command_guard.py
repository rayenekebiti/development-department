#!/usr/bin/env python3
"""PreToolUse(Bash) guard for the controlled run: argument checks the allowlist cannot express.

The launcher allows git by subcommand prefix (`git diff:*`), and a prefix accepts any later option:
`git diff --output=<path>` writes a file, `-c core.pager=<cmd>` or `--ext-diff` run a program, `-C`,
`--git-dir` and `--work-tree` point git at another repository, and git accepts abbreviated long options
(`--out=<path>`). So this hook is an allowlist, not a denylist: every git invocation, wherever it
appears in the command, must use a known subcommand and only options listed for it. It also rejects
`verification.py ... --cwd <path>` unless the path is absolute and inside the fixture
(OBSERVER_FIXTURE_ROOT). It is a second layer under the Bash sandbox, not a replacement for it.

Parsing: the command is split with shlex using punctuation characters, so `;`, `&&`, `|`, `(`, `)`,
redirections and newlines end a segment even with no spaces around them. Within a segment, a token
whose basename is `git` starts an invocation; env assignments before it, command or process
substitution, and `$`, backticks, `{`, glob characters (`*?[`) or a leading `~` in its arguments are
rejected (the shell, not this hook, would decide what they mean; an expanded glob can produce an option).
A backslash-newline (bash joins those lines, shlex does not), a carriage return or another control
character anywhere in a command is rejected, as is a `#` that starts a word (bash treats the rest of the
line as a comment, shlex does not, so a comment could hide a git call from this check), and extended
globs or process substitution (`@(..)`, `<(..)`). In every command, `$` (except `$HOME`) and backticks
are rejected, because `g$'it'`, `$'\x67it'` and `a=gi; b=t; $a$b` name git without shlex seeing it, and
a command word with glob or brace characters (`/usr/bin/gi[t]`) is rejected for the same reason. A command it cannot parse and that mentions git or the
runner is rejected.
The check runs on the parsed tokens, so a spelling such as g""it is still a git call.
Not covered, because the exact-command allowlist already refuses them: git inside a quoted `sh -c`
string. Quoted tokens that equal `git` (a commit message that is just "git") are treated as a call.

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
# The command word itself cannot be a glob or brace pattern (`/usr/bin/gi[t]`, `gi{t,}`, `gi?`): its
# spelling would not contain `git` although the shell runs it. Also checked after common wrappers.
WRAPPERS = frozenset({"env", "command", "exec", "builtin", "time", "nice", "nohup", "xargs", "sudo", "stdbuf",
                      "timeout", "setsid", "!"})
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


def reason(command, root):
    if UNPARSEABLE.search(command):
        return "line continuations and control characters are not allowed in a command"
    if COMMENT.search(command):
        return "shell comments (a word starting with #) are not allowed in a command"
    if DOLLAR.search(command):
        return "variables, ANSI-C quoting and command substitution ($, backticks) are not allowed in a command"
    mentioned = "git" in command or RUNNER in command
    try:
        parsed = list(segments(tokenize(command)))
    except ValueError:
        return "command could not be parsed" if mentioned else None
    for segment in parsed:
        for token in segment:
            if ASSIGNMENT.match(token) or token in WRAPPERS or token.startswith("-"):
                continue
            if any(mark in token for mark in ("*", "?", "[", "{")):
                return "the command word cannot contain glob or brace characters"
            break
    named = {Path(token).name for segment in parsed for token in segment}
    if not (mentioned or named & {"git", RUNNER}):
        return None
    if "`" in command or "$(" in command or "${" in command:
        return "command substitution is not allowed in a git or evidence-runner command"
    if EXTGLOB.search(command):
        return "extended globs and process substitution are not allowed in a git or evidence-runner command"
    for segment in parsed:
        for index, token in enumerate(segment):
            name = Path(token).name
            if name == "git":
                problem = check_git(segment, index)
            elif name == RUNNER:
                problem = check_runner(segment, root)
            else:
                continue
            if problem:
                return problem
    return None


def main():
    try:
        payload = json.load(sys.stdin)
        command = ((payload.get("tool_input") or {}).get("command")) or ""
    except (ValueError, AttributeError):
        command = None
    if command is None:
        return 0  # not a payload we understand; the allowlist still applies
    problem = reason(command, os.environ.get("OBSERVER_FIXTURE_ROOT", ""))
    if problem:
        print(problem, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
