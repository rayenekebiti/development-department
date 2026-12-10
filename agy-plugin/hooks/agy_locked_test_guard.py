#!/usr/bin/env python3
"""PreToolUse(*) hook for Antigravity: block model access to locked tests.

Denies any tool call whose arguments reference the locked-tests store,
hardened runner store/config, or glob/wildcard patterns targeting them.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_hook_io  # noqa: E402
import locked_tests  # noqa: E402

LOCKED_PATTERNS = re.compile(
    r"\b(AGY_LOCKED_TESTS_DIR|DD_LOCKED_STORE|DD_LOCKED_RUNNER_CONFIG)\b"
    r"|locked[-_]tests|dd[-_]locked|locked-runner\.json"
    r"|/var/lib/dd-locked|/etc/development-department"
    r"|\.config/development-department/lock",
    re.I,
)


def blocked_reason(event):
    paths = [os.path.realpath(p) for p in locked_tests.all_registered_paths()]
    raw_root = locked_tests.locked_root()
    if raw_root not in paths:
        paths.append(raw_root)

    for text in agy_hook_io.iter_strings(agy_hook_io.tool_args(event)):
        if LOCKED_PATTERNS.search(text):
            return "Blocked: models cannot access, inspect, or modify locked tests or the locked-test runner."
        expanded = os.path.expanduser(text)
        for p in paths:
            if p and (p in expanded or p in text):
                return "Blocked: this path belongs to the locked acceptance tests store."
            try:
                if os.path.isabs(expanded) and os.path.commonpath([os.path.realpath(expanded), p]) == p:
                    return "Blocked: this path is inside the locked acceptance tests store."
            except ValueError:
                pass
    return None


def main():
    event = agy_hook_io.read_event()
    if not event:
        agy_hook_io.allow_pretool()
        return 0
    reason = blocked_reason(event)
    if reason:
        agy_hook_io.deny_pretool(reason)
    else:
        agy_hook_io.allow_pretool()
    return 0


if __name__ == "__main__":
    sys.exit(main())
