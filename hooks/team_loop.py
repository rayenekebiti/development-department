#!/usr/bin/env python3
"""Auto-continue loop with bounded autonomy and machine-checked completion.

  stop   (Stop hook)              IN PROGRESS -> continue within turn/time budgets.
                                  VERIFIED -> require a valid FINALIZED execution record.
                                  NEEDS YOU / BLOCKED -> stop for the operator.
  reset  (UserPromptSubmit hook)  A user message resets the counters and clock.

Set TEAM_LOOP_MAX (default 12), TEAM_LOOP_MAX_MINUTES (default 60), and TEAM_REQUIRE_CI=1 to make
completion require successful GitHub checks on the exact final HEAD. No model calls.
"""
import json
import os
import re
import sys
import time

import verification

MAX = int(os.environ.get("TEAM_LOOP_MAX", "12"))
MAX_MINUTES = int(os.environ.get("TEAM_LOOP_MAX_MINUTES", "60"))
REQUIRE_CI = os.environ.get("TEAM_REQUIRE_CI", "").lower() in {"1", "true", "yes", "on"}
STATUS = re.compile(r"STATUS:\s*\**\s*(VERIFIED|IN PROGRESS|NEEDS YOU|BLOCKED)\b[\s\-–—:]*(.*)", re.I)


def state_dir():
    return os.path.abspath(os.path.expanduser(os.environ.get(
        "TEAM_LOOP_STATE_DIR", "~/.claude/hooks-state/team-loop")))


def state_path(session):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session or "unknown")
    return os.path.join(state_dir(), safe + ".json")


def load(session):
    try:
        with open(state_path(session), encoding="utf-8") as f:
            state = json.load(f)
        state.setdefault("started_at", time.time())
        return state
    except Exception:
        return {"count": 0, "last_next": "", "repeats": 0, "started_at": time.time()}


def save(session, state):
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    temporary = state_path(session) + ".tmp"
    with open(temporary, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(temporary, state_path(session))


def clear(session):
    try:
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


def pause(session, message):
    clear(session)
    print(json.dumps({"systemMessage": message + " Reply to let it keep going."}))


def continue_work(session, next_step, error=None):
    state = load(session)
    state["count"] += 1
    state["repeats"] = state["repeats"] + 1 if next_step and next_step == state["last_next"] else 0
    state["last_next"] = next_step
    if state["count"] > MAX:
        pause(session, f"Team loop paused after {MAX} automatic continues.")
        return
    if time.time() - state["started_at"] > MAX_MINUTES * 60:
        pause(session, f"Team loop paused after {MAX_MINUTES} minutes of automatic work.")
        return
    if state["repeats"] >= 3:
        pause(session, "Team loop paused: the same next step came up 4 times in a row without progress "
                       f"({next_step[:120]}). Reply to steer it.")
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


def on_stop(event):
    session = event.get("session_id", "")
    msg = event.get("last_assistant_message")
    if isinstance(msg, (list, dict)):
        msg = json.dumps(msg)
    if not msg:
        msg = last_text_from_transcript(event.get("transcript_path", ""))
    matches = STATUS.findall(msg or "")
    if not matches:
        return
    status, rest = matches[-1]
    status = status.upper()
    next_step = re.sub(r"^\s*next\s*:\s*", "", rest.strip(), flags=re.I).strip("* ")[:300]

    if status == "VERIFIED":
        try:
            verification.validate_final_message(msg, event.get("cwd") or ".", REQUIRE_CI)
        except verification.VerificationError as exc:
            continue_work(session, "replace the unsupported VERIFIED claim with valid execution evidence",
                          error=str(exc))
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
