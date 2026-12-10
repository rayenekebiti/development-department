#!/usr/bin/env python3
"""PreToolUse hook for Antigravity: block tool calls carrying a live Stripe secret key."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_hook_io  # noqa: E402

sys.path.insert(0, agy_hook_io.repo_hooks_dir())
import live_key_guard  # noqa: E402


def main():
    event = agy_hook_io.read_event()
    if not event:
        agy_hook_io.allow_pretool()
        return 0
    blob = json.dumps(agy_hook_io.tool_args(event))
    if live_key_guard.LIVE_SECRET.search(blob):
        agy_hook_io.deny_pretool(
            "Blocked: this call contains a live Stripe secret key. Use a test-mode "
            "key (sk_test_...) and read keys from env vars by name; never write, "
            "print, or send live secrets."
        )
    else:
        agy_hook_io.allow_pretool()
    return 0


if __name__ == "__main__":
    sys.exit(main())
