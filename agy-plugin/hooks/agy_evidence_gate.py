#!/usr/bin/env python3
"""Stop hook for Antigravity coding subagents: machine-checked evidence gate.

When a coding subagent (feature-builder, test-writer, auth-payments,
boilerplate-renamer, frontend-ux) finishes a turn, verifies that it reported
valid, current EVIDENCE ids from verification.py and a WORKTREE path (or a
structured VERIFICATION BLOCKED reason). Rejects prose-only claims by returning
{"decision": "continue", "reason": ...}.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_hook_io  # noqa: E402
import agy_role_tracker  # noqa: E402

sys.path.insert(0, agy_hook_io.repo_hooks_dir())
import evidence_gate  # noqa: E402
import verification  # noqa: E402

STOP_ABORT_REASONS = {"USER_CANCELED", "ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"}


def main():
    event = agy_hook_io.read_event()
    if not event or event.get("terminationReason") in STOP_ABORT_REASONS:
        agy_hook_io.empty_ok()
        return 0

    role = agy_role_tracker.resolve_role(event)
    if role not in evidence_gate.REQUIRED_KIND:
        agy_hook_io.empty_ok()
        return 0

    msg = event.get("lastAssistantMessage") or agy_hook_io.last_assistant_text(event.get("transcriptPath", ""))
    base_sha = agy_role_tracker.resolve_base_sha(event)
    payload = {
        "last_assistant_message": msg,
        "agent_type": role,
        "agent_id": event.get("conversationId") or "",
    }
    if event.get("cwd"):
        payload["cwd"] = event.get("cwd")
    if base_sha:
        payload["base_sha"] = base_sha
    try:
        evidence_gate.validate_event(payload)
        agy_hook_io.empty_ok()
        return 0
    except verification.VerificationError as exc:
        err_text = str(exc)
        blocker = evidence_gate.BLOCKER.search(str(msg)) if not verification.EVIDENCE.search(str(msg)) else None
        if blocker and len(blocker.group(1).strip()) >= 10:
            try:
                evidence_gate._check_blocker_diff(payload, str(msg))
                agy_hook_io.empty_ok()
                return 0
            except verification.VerificationError as diff_exc:
                err_text = str(diff_exc)
        reason = (
            err_text
            + " Run each check through "
            + '`python3 -I "$HOME/.gemini/config/plugins/development-department/hooks/verification.py" run --kind test -- <command>`'
            + " and report the EVIDENCE and WORKTREE lines. If execution is genuinely impossible, end with "
            + "`VERIFICATION BLOCKED: <specific reason>`."
        )
        agy_hook_io.continue_stop(reason)
        return 0


if __name__ == "__main__":
    sys.exit(main())
