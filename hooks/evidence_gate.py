#!/usr/bin/env python3
"""SubagentStop gate backed by execution records, not claims in the agent's prose.

Coding agents finish with one or more ``EVIDENCE: <id>`` lines emitted by ``verification.py run``.
The gate reruns the worktree fingerprint and rejects missing, failed, foreign, or stale evidence.
A structured ``VERIFICATION BLOCKED: <reason>`` line may end the subagent, but the lead still
cannot finalize without real passing evidence. Retries are validated exactly like first stops.
"""
import json
import os
import re
import sys

# Settings run hooks with `python3 -I`, which leaves this directory off sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verification  # noqa: E402

BLOCKER = re.compile(r"^\s*VERIFICATION BLOCKED:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
WORKTREE = re.compile(r"^\s*WORKTREE:\s*(.+?)\s*$", re.MULTILINE)
REQUIRED_KIND = {
    "feature-builder": {"test"},
    "auth-payments": {"test"},
    "test-writer": {"test"},
    "frontend-ux": {"test", "build", "check"},
    "boilerplate-renamer": {"test", "build", "check"},
}


def validate_event(event):
    msg = event.get("last_assistant_message") or ""
    if isinstance(msg, (list, dict)):
        msg = json.dumps(msg)
    ids = verification.EVIDENCE.findall(msg)
    if not ids:
        raise verification.VerificationError(
            "No execution evidence was reported. Run each check with `python3 -I "
            "$HOME/.claude/hooks/team/verification.py run --kind test -- <command>` and end with "
            "the EVIDENCE lines it prints and a WORKTREE: <absolute path> line. Prose such as "
            "'tests passed' is not evidence.")
    worktrees = WORKTREE.findall(msg)
    if len(worktrees) != 1 or not os.path.isabs(worktrees[0]):
        raise verification.VerificationError(
            "Report exactly one `WORKTREE: <absolute path>` line for the isolated agent checkout.")
    current = verification.snapshot(worktrees[0])
    records = verification.validate_checks(ids, current)
    required = REQUIRED_KIND.get(event.get("agent_type"), set())
    if required and not any(r.get("kind") in required for r in records):
        raise verification.VerificationError(
            f"This role requires a recorded { '/'.join(sorted(required)) } check on the final files.")
    return records


def main():
    try:
        event = json.load(sys.stdin)
    except Exception:
        return 0
    msg = event.get("last_assistant_message") or ""
    try:
        validate_event(event)
        return 0
    except verification.VerificationError as exc:
        # A structured, reason-bearing blocker may return to the lead. It is not acceptance:
        # finalization still needs actual passing checks on the integrated result.
        blocker = BLOCKER.search(str(msg)) if not verification.EVIDENCE.search(str(msg)) else None
        if blocker and len(blocker.group(1).strip()) >= 10:
            return 0
        reason = str(exc)
    print(json.dumps({
        "decision": "block",
        "reason": reason + " If execution is genuinely impossible, end with "
                           "`VERIFICATION BLOCKED: <specific reason>` instead of claiming verification; "
                           "the team-lead cannot mark the work VERIFIED.",
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
