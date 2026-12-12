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
import test_integrity  # noqa: E402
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


def _check_worktree_diff(event, target_dir):
    base_sha = event.get("base_sha") or test_integrity.resolve_subagent_base(
        event.get("agent_id", ""), target_dir
    )
    diff_report = test_integrity.check_diff(target_dir, base_sha=base_sha)
    if not diff_report.get("ok"):
        raise verification.VerificationError(verification.format_integrity_error(diff_report))


def _is_git_checkout(path):
    if not isinstance(path, str) or not path or "\x00" in path or not os.path.isdir(path):
        return False
    return verification.git(path, "rev-parse", "--show-toplevel", check=False).returncode == 0


def _check_blocker_diff(event, msg_text):
    worktrees = WORKTREE.findall(msg_text)
    if len(worktrees) > 1:
        raise verification.VerificationError(
            "Report at most one `WORKTREE: <absolute path>` line for VERIFICATION BLOCKED."
        )

    cwd = event.get("cwd")
    cwd_is_git = _is_git_checkout(cwd)

    if len(worktrees) == 1:
        target = worktrees[0].strip()
        if "\x00" in target:
            raise verification.VerificationError(f"Reported WORKTREE {target!r} contains a null byte.")
        if not os.path.isabs(target):
            raise verification.VerificationError(
                f"Reported WORKTREE {target!r} must be an absolute path."
            )
        if not os.path.isdir(target):
            raise verification.VerificationError(f"Reported WORKTREE {target!r} does not exist.")
        if not _is_git_checkout(target):
            raise verification.VerificationError(
                f"Reported WORKTREE {target!r} is not a git checkout."
            )
        if cwd_is_git:
            try:
                target_root = test_integrity._git_root(target)
                cwd_root = test_integrity._git_root(cwd)
                if test_integrity._project_id(target_root) != test_integrity._project_id(cwd_root):
                    raise verification.VerificationError(
                        "Reported WORKTREE belongs to a different repository than cwd."
                    )
            except test_integrity.TestIntegrityError as exc:
                raise verification.VerificationError(str(exc)) from exc
            if os.path.realpath(target_root) != os.path.realpath(cwd_root):
                _check_worktree_diff(event, cwd)
        _check_worktree_diff(event, target)
        return

    if cwd_is_git:
        _check_worktree_diff(event, cwd)
        return

    raise verification.VerificationError(
        "VERIFICATION BLOCKED requires a valid git checkout in cwd or a `WORKTREE: <absolute path>` line."
    )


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
    if len(worktrees) != 1 or "\x00" in worktrees[0] or not os.path.isabs(worktrees[0]):
        raise verification.VerificationError(
            "Report exactly one `WORKTREE: <absolute path>` line for the isolated agent checkout.")
    current = verification.snapshot(worktrees[0])
    records = verification.validate_checks(ids, current)
    required = REQUIRED_KIND.get(event.get("agent_type"), set())
    if required and not any(r.get("kind") in required for r in records):
        raise verification.VerificationError(
            f"This role requires a recorded { '/'.join(sorted(required)) } check on the final files.")
    _check_worktree_diff(event, worktrees[0])
    return records


def main():
    try:
        event = json.load(sys.stdin)
    except Exception:
        return 0
    msg = event.get("last_assistant_message") or ""
    msg_text = json.dumps(msg) if isinstance(msg, (list, dict)) else str(msg)
    try:
        validate_event(event)
        return 0
    except verification.VerificationError as exc:
        # A structured, reason-bearing blocker may return to the lead. It is not acceptance:
        # finalization still needs actual passing checks on the integrated result.
        blocker = BLOCKER.search(msg_text) if not verification.EVIDENCE.search(msg_text) else None
        if blocker and len(blocker.group(1).strip()) >= 10:
            try:
                _check_blocker_diff(event, msg_text)
                return 0
            except verification.VerificationError as diff_exc:
                reason = str(diff_exc)
        else:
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
