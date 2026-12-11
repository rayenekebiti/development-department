#!/usr/bin/env python3
"""Auto-continue loop with bounded autonomy and machine-checked completion.

  stop   (Stop hook)              IN PROGRESS -> continue within turn/time budgets.
                                  VERIFIED -> require a valid FINALIZED execution record.
                                  NEEDS YOU / BLOCKED -> stop for the operator.
  reset  (UserPromptSubmit hook)  A user message resets the counters and clock.

Set TEAM_LOOP_MAX (default 12), TEAM_LOOP_MAX_MINUTES (default 60), and TEAM_REQUIRE_CI=1 to make
completion require successful GitHub checks on the exact final HEAD. No model calls.
"""
import contextlib
import fcntl
import json
import math
import os
import re
import sys
import tempfile
import time

# Settings run hooks with `python3 -I`, which leaves this directory off sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verification  # noqa: E402

MAX = int(os.environ.get("TEAM_LOOP_MAX", "12"))
MAX_MINUTES = int(os.environ.get("TEAM_LOOP_MAX_MINUTES", "60"))
REQUIRE_CI = os.environ.get("TEAM_REQUIRE_CI", "").lower() in {"1", "true", "yes", "on"}
# Only the final line counts (the team lead's contract), so a status quoted mid-message, e.g. in an
# explanation of this hook, is not a claim. A closing code fence after it is allowed.
STATUS = re.compile(r"^\s*\**\s*STATUS:\s*\**\s*(VERIFIED|IN PROGRESS|NEEDS YOU|BLOCKED)\b[\s\-–—:]*(.*)$",
                    re.I)
FENCE = re.compile(r"^\s*(```|~~~)\s*$")


def final_status(msg):
    """Return (status, rest) from the last non-empty, non-fence line, or None."""
    for line in reversed((msg or "").splitlines()):
        if not line.strip() or FENCE.match(line):
            continue
        match = STATUS.match(line)
        return match.groups() if match else None
    return None


def state_dir():
    return os.path.abspath(os.path.expanduser(os.environ.get(
        "TEAM_LOOP_STATE_DIR", "~/.claude/hooks-state/team-loop")))


def state_path(session):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session or "unknown")
    return os.path.join(state_dir(), safe + ".json")


class LoopStateError(Exception):
    pass


def default_state():
    return {"count": 0, "last_next": "", "repeats": 0, "started_at": time.time(), "paused": False}


def load(session):
    try:
        with open(state_path(session), encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("state is not an object")
        state.setdefault("started_at", time.time())
        state.setdefault("paused", False)
        if (not isinstance(state.get("count"), int) or state["count"] < 0
                or not isinstance(state.get("repeats"), int) or state["repeats"] < 0
                or not isinstance(state.get("last_next"), str)
                or not isinstance(state.get("paused"), bool)
                or not isinstance(state.get("started_at"), (int, float))
                or not math.isfinite(state["started_at"]) or state["started_at"] <= 0):
            raise ValueError("state has invalid fields")
        return state
    except FileNotFoundError:
        return default_state()
    except (OSError, ValueError, TypeError) as exc:
        raise LoopStateError(f"cannot load loop state: {exc}") from exc


def save(session, state):
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=state_dir())
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.chmod(temporary, 0o600)
            json.dump(state, f)
        os.replace(temporary, state_path(session))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextlib.contextmanager
def locked(session):
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    with open(state_path(session) + ".lock", "a+", encoding="utf-8") as lock:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def clear(session):
    try:
        with locked(session):
            os.remove(state_path(session))
    except OSError:
        pass


def last_text_from_transcript(path):
    """Fallback when the event has no last_assistant_message: last assistant text in the JSONL."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()[-200:]
    except Exception:
        return ""
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except Exception:
            continue
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            if any(t.strip() for t in texts):
                return "\n".join(texts)
    return ""


def pause(session, message, state=None):
    # Keep a tombstone so queued stop hooks cannot reset the budget and continue after a pause.
    paused = state if isinstance(state, dict) else default_state()
    paused["paused"] = True
    try:
        save(session, paused)
    except OSError:
        pass
    print(json.dumps({"systemMessage": message + " Save a checkpoint with task_state.py checkpoint if needed; reply to let it keep going."}))


def continue_work(session, next_step, error=None):
    try:
        with locked(session):
            state = load(session)
            if state["paused"]:
                rejected = f"Completion rejected: {error} " if error else ""
                print(json.dumps({"systemMessage": rejected + "Team loop is paused. Reply to reset its "
                                                   "budget and let it keep going."}))
                return
            state["count"] += 1
            state["repeats"] = (state["repeats"] + 1
                                if next_step and next_step == state["last_next"] else 0)
            state["last_next"] = next_step
            if state["count"] > MAX:
                pause(session, f"Team loop paused after {MAX} automatic continues.", state)
                return
            if time.time() - state["started_at"] > MAX_MINUTES * 60:
                pause(session, f"Team loop paused after {MAX_MINUTES} minutes of automatic work.", state)
                return
            if state["repeats"] >= 3:
                pause(session, "Team loop paused: the same next step came up 4 times in a row without "
                               f"progress ({next_step[:120]}). Reply to steer it.")
                return
            save(session, state)
            prefix = f"Completion rejected: {error} " if error else ""
            print(json.dumps({
                "decision": "block",
                "reason": prefix + f"Team loop (auto-continue {state['count']}/{MAX}): keep going with: "
                          f"{next_step or 'the next step'}. Don't wait for the user. If you need a decision, "
                          "use AskUserQuestion; if the user must act outside the chat, end with STATUS: NEEDS YOU. "
                          "End every turn with a STATUS line.",
            }))
    except (LoopStateError, OSError) as exc:
        pause(session, f"Team loop paused because its saved state is unreadable: {exc}.")


def on_stop(event):
    session = event.get("session_id", "")
    msg = event.get("last_assistant_message")
    if isinstance(msg, list):  # content blocks: keep the text with its line breaks
        msg = "\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in msg)
    elif isinstance(msg, dict):
        msg = msg.get("text") if isinstance(msg.get("text"), str) else json.dumps(msg)
    if not msg:
        msg = last_text_from_transcript(event.get("transcript_path", ""))
    found = final_status(msg)
    if not found:
        return
    status, rest = found
    status = status.upper()
    next_step = re.sub(r"^\s*next\s*:\s*", "", rest.strip(), flags=re.I).strip("* ")[:300]

    if status == "VERIFIED":
        cwd = event.get("cwd") or os.getcwd()
        try:
            verification.validate_final_message(msg, cwd, REQUIRE_CI)
        except verification.VerificationError as exc:
            err_msg = str(exc)
            next_action = (
                "fix the test-integrity violation and re-finalize before claiming VERIFIED"
                if "test integrity" in err_msg.lower()
                else "replace the unsupported VERIFIED claim with valid execution evidence"
            )
            continue_work(session, next_action, error=err_msg)
            return
        clear(session)
        return
    if status != "IN PROGRESS":
        clear(session)
        return
    continue_work(session, next_step)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "stop"
    try:
        event = json.load(sys.stdin)
    except Exception:
        return 0
    if mode == "reset":
        clear(event.get("session_id", ""))
    else:
        on_stop(event)
    return 0


if __name__ == "__main__":
    sys.exit(main())
