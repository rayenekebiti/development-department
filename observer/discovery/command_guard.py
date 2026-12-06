#!/usr/bin/env python3
"""PreToolUse(Bash) guard for the controlled run: argument checks the allowlist cannot express.

The launcher allows git by subcommand prefix (`git diff:*`), and a prefix accepts any later option:
`git diff --output=<path>` writes a file, `-c core.pager=<cmd>` or `--ext-diff` run a program, `-C`,
`--git-dir` and `--work-tree` point git at another repository. This hook rejects those options anywhere
in a command that runs git, and rejects `verification.py ... --cwd <path>` unless the path is inside the
fixture (OBSERVER_FIXTURE_ROOT). It is a second layer under the Bash sandbox, not a replacement for it.

Standard library only. Exit 2 with a reason on stderr denies the call; anything else allows it. A
payload it cannot parse for a command that mentions git is denied (fail closed).
"""
import json
import os
import shlex
import sys
from pathlib import Path

FORBIDDEN_GIT_OPTIONS = frozenset({
    "-c", "-C", "-o", "-O", "--output", "--ext-diff", "--no-index", "--exec", "--exec-path",
    "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--upload-pack",
    "--receive-pack", "--open-files-in-pager", "--paginate", "--pager", "--textconv", "--template",
    "--separate-git-dir", "--no-verify",
})
RUNNER = "verification.py"


def option_key(token):
    return token.split("=", 1)[0]


def check_git(tokens):
    for token in tokens:
        key = option_key(token)
        if key in FORBIDDEN_GIT_OPTIONS:
            return f"git option {key} is not allowed in the controlled run"
        # `-ofile` / `-ccore.pager=x`: a short option with its value attached
        if len(token) > 2 and token[0] == "-" and token[1] in "cCoO":
            return f"git option {token[:2]} is not allowed in the controlled run"
    return None


def check_runner(tokens, root):
    for index, token in enumerate(tokens):
        if option_key(token) != "--cwd":
            continue
        value = token.split("=", 1)[1] if "=" in token else (tokens[index + 1] if index + 1 < len(tokens) else "")
        if not root:
            return "--cwd is not allowed: the fixture root is unknown"
        try:
            target = Path(os.path.expanduser(value)).resolve()
            base = Path(root).resolve()
        except (OSError, RuntimeError, ValueError):
            return "--cwd could not be resolved"
        if target != base and base not in target.parents:
            return "--cwd must be inside the fixture"
    return None


def reason(command, root):
    if "git" not in command and RUNNER not in command:
        return None
    try:
        tokens = shlex.split(command, comments=False, posix=True)
    except ValueError:
        return "command could not be parsed"
    names = {Path(token).name for token in tokens}
    if "git" in names:
        problem = check_git(tokens)
        if problem:
            return problem
    if any(Path(token).name == RUNNER for token in tokens):
        return check_runner(tokens, root)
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
