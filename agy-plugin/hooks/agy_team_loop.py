#!/usr/bin/env python3
"""Antigravity Stop & PreInvocation loop controller with locked-tests gate.

  reset (PreInvocation): clears loop state at invocationNum == 0 (new user turn).
  stop  (Stop):          IN PROGRESS -> {"decision": "continue", "reason": ...}
                         VERIFIED -> validates FINALIZED + runs locked_tests.py
                         NEEDS YOU / BLOCKED -> allows stop.
"""
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_hook_io  # noqa: E402
import locked_tests  # noqa: E402

sys.path.insert(0, agy_hook_io.repo_hooks_dir())
import team_loop  # noqa: E402
import verification  # noqa: E402

STOP_ABORT_REASONS = {"USER_CANCELED", "ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"}


def continue_or_pause(session, next_step, error=None):
    try:
        with team_loop.locked(session):
            state = team_loop.load(session)
            if state["paused"]:
                return None
            state["count"] += 1
            state["repeats"] = (
                state["repeats"] + 1 if next_step and next_step == state["last_next"] else 0
            )
            state["last_next"] = next_step
            if state["count"] > team_loop.MAX or (time.time() - state["started_at"] > team_loop.MAX_MINUTES * 60) or state["repeats"] >= 3:
                state["paused"] = True
                team_loop.save(session, state)
                return None
            team_loop.save(session, state)
            prefix = f"Completion rejected: {error} " if error else ""
            return (
                prefix
                + f"Team loop (auto-continue {state['count']}/{team_loop.MAX}): keep going with: "
                + f"{next_step or 'the next step'}. Don't wait for the user. If you need a decision, "
                + "use ask_question; if the user must act outside the chat, end with STATUS: NEEDS YOU. "
                + "End every turn with a STATUS line."
            )
    except (team_loop.LoopStateError, OSError):
        return None


def is_subagent(event):
    conv = (event or {}).get("conversationId") or ""
    root = (event or {}).get("rootConversationId") or ""
    return bool(conv and root and conv != root)


def on_stop(event):
    if is_subagent(event) or event.get("terminationReason") in STOP_ABORT_REASONS:
        agy_hook_io.empty_ok()
        return
    session = event.get("conversationId") or ""
    msg = event.get("lastAssistantMessage") or agy_hook_io.last_assistant_text(event.get("transcriptPath", ""))
    found = team_loop.final_status(msg)
    if not found:
        agy_hook_io.empty_ok()
        return

    status, rest = found
    status = status.upper()
    next_step = re.sub(r"^\s*next\s*:\s*", "", rest.strip(), flags=re.I).strip("* ")[:300]
    cwd = event.get("cwd") or "."

    if status == "VERIFIED":
        try:
            verification.validate_final_message(msg, cwd, team_loop.REQUIRE_CI)
            locked_res = locked_tests.run_locked_tests(cwd, require_clean=True)
            if not locked_res.get("passed", False):
                summary = locked_res.get("summary") or f"exit code {locked_res.get('exit_code')}"
                raise verification.VerificationError(f"Locked acceptance tests failed:\n{summary}")
        except (verification.VerificationError, locked_tests.LockedTestError, subprocess.TimeoutExpired) as exc:
            reason = continue_or_pause(
                session,
                "fix the failing checks or locked acceptance tests and re-finalize before claiming VERIFIED",
                error=str(exc),
            )
            if reason:
                agy_hook_io.continue_stop(reason)
            else:
                agy_hook_io.empty_ok()
            return
        team_loop.clear(session)
        agy_hook_io.empty_ok()
        return

    if status != "IN PROGRESS":
        team_loop.clear(session)
        agy_hook_io.empty_ok()
        return

    reason = continue_or_pause(session, next_step)
    if reason:
        agy_hook_io.continue_stop(reason)
    else:
        agy_hook_io.empty_ok()


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "stop"
    event = agy_hook_io.read_event()
    if not event:
        agy_hook_io.empty_ok()
        return 0
    if mode == "reset":
        if not is_subagent(event) and event.get("invocationNum", 0) == 0:
            team_loop.clear(event.get("conversationId") or "")
        agy_hook_io.empty_ok()
    else:
        on_stop(event)
    return 0


if __name__ == "__main__":
    sys.exit(main())
