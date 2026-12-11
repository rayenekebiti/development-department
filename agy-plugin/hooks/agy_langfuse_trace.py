#!/usr/bin/env python3
"""Antigravity Stop hook adapter for Langfuse context/token tracing."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_hook_io  # noqa: E402

sys.path.insert(0, agy_hook_io.repo_hooks_dir())
import langfuse_trace  # noqa: E402


def main():
    event = agy_hook_io.read_event()
    if event:
        langfuse_trace.trace_event(event, runtime="agy")
    agy_hook_io.empty_ok()
    return 0


if __name__ == "__main__":
    sys.exit(main())
