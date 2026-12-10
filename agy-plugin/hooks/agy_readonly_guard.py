#!/usr/bin/env python3
"""PreToolUse(run_command|invoke_subagent) hook for Antigravity:
1. Records invoke_subagent TypeName -> prompt for role tracking.
2. Denies state-modifying shell commands when running inside a read-only subagent
   (security-reviewer, code-reviewer, codebase-scout).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_hook_io  # noqa: E402
import agy_role_tracker  # noqa: E402

sys.path.insert(0, agy_hook_io.repo_hooks_dir())
import readonly_guard  # noqa: E402

READONLY_ROLES = {"security-reviewer", "code-reviewer", "codebase-scout"}


def main():
    event = agy_hook_io.read_event()
    if not event:
        agy_hook_io.allow_pretool()
        return 0

    name = agy_hook_io.tool_name(event)
    args = agy_hook_io.tool_args(event)

    if name == "invoke_subagent":
        root = event.get("rootConversationId") or event.get("conversationId") or ""
        agy_role_tracker.record_invoke(root, args.get("TypeName") or "", args.get("Prompt") or "")
        agy_hook_io.allow_pretool()
        return 0

    if name == "run_command":
        role = agy_role_tracker.resolve_role(event)
        if role in READONLY_ROLES:
            cmd = args.get("CommandLine") or args.get("command") or ""
            why = readonly_guard.reason_for(cmd)
            if why:
                agy_hook_io.deny_pretool(
                    f"Read-only agent ({role}): this command {why}. Report the change as a "
                    "suggested fix instead of making it."
                )
                return 0

    agy_hook_io.allow_pretool()
    return 0


if __name__ == "__main__":
    sys.exit(main())
