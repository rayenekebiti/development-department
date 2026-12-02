#!/usr/bin/env python3
"""SubagentStop gate backed by execution records, not claims in the agent's prose.

Coding agents finish with one or more ``EVIDENCE: <id>`` lines emitted by ``verification.py run``.
The gate reruns the worktree fingerprint and rejects missing, failed, foreign, or stale evidence.
An explicitly explained blocker may end the subagent, but the lead still cannot finalize without
real passing evidence. ``stop_hook_active`` guarantees at most one retry.
"""
import json
import re
import sys

import verification

EXPLAINED = re.compile(
    r"\b(couldn'?t|could not|can'?t|cannot|unable to)\s+(run|execute)|no tests? (exist|found|to run)"
    r"|not run|didn'?t run|did not run|blocked|need(s)? (your|a) (decision|answer)|question",
    re.IGNORECASE,
)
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
            "the EVIDENCE lines it prints. Prose such as 'tests passed' is not evidence.")
    current = verification.snapshot(event.get("cwd") or ".")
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
    if event.get("stop_hook_active"):
        return 0
    msg = event.get("last_assistant_message") or ""
    try:
        validate_event(event)
        return 0
    except verification.VerificationError as exc:
        # A blocked agent may return the reason to the lead. This is not acceptance: finalization
        # still needs actual passing checks, so an explanation cannot turn into STATUS: VERIFIED.
        if not verification.EVIDENCE.search(str(msg)) and EXPLAINED.search(str(msg)):
            return 0
        reason = str(exc)
    print(json.dumps({
        "decision": "block",
        "reason": reason + " If execution is genuinely impossible, state the concrete blocker instead "
                           "of claiming verification; the team-lead cannot mark the work VERIFIED.",
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
