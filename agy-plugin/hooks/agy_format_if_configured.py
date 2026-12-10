#!/usr/bin/env python3
"""PostToolUse(edit_file|write_file) hook for Antigravity: format edited files if configured."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_hook_io  # noqa: E402

sys.path.insert(0, agy_hook_io.repo_hooks_dir())
import format_if_configured  # noqa: E402


def main():
    event = agy_hook_io.read_event()
    if not event:
        agy_hook_io.empty_ok()
        return 0
    args = agy_hook_io.tool_args(event)
    path = args.get("Path") or args.get("TargetFile") or args.get("file_path") or ""
    if path:
        if not os.path.isabs(path):
            path = os.path.join(event.get("cwd") or os.getcwd(), path)
        if os.path.isfile(path):
            found = format_if_configured.command_for(path)
            if found:
                cmd, cwd = found
                try:
                    subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=30)
                except Exception:
                    pass
    agy_hook_io.empty_ok()
    return 0


if __name__ == "__main__":
    sys.exit(main())
