#!/usr/bin/env python3
"""Event-sourced task state and crash-resilient checkpoints for development-department.

Stores append-only JSON events outside the git repository
(~/.local/state/development-department/projects/<project-hash>/events/) so
task tracking never dirties verification.py's worktree fingerprint, while all
worktrees of the same repository share one state stream.

Commands:
  init        Record the run's goal, plan path, base SHA, and branch.
  task create Create a tracked task with owner, files, and initial status.
  task update Update task status, owner, integrated commit, evidence id, note, or blocker.
  task list   List tasks (text or --json), optionally filtered by --status or --owner.
  checkpoint  Save a structured summary + next step bound to current HEAD.
  resume      Fold all events into a concise recovery briefing for a new session/model.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid

TASK_STATUSES = ("open", "assigned", "in_progress", "review", "done", "blocked", "cancelled")


class TaskStateError(Exception):
    pass


def state_root():
    return os.path.abspath(os.path.expanduser(os.environ.get(
        "DD_TASK_STATE_DIR", "~/.local/state/development-department/projects")))


def git_capture(cwd, *args):
    proc = subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def project_identity(project):
    path = os.path.abspath(os.path.expanduser(project or "."))
    common = git_capture(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    canonical = os.path.realpath(common) if common else os.path.realpath(path)
    key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return canonical, key


def project_dir(project):
    _, key = project_identity(project)
    return os.path.join(state_root(), key)


def events_dir(project):
    return os.path.join(project_dir(project), "events")


@contextlib.contextmanager
def locked(project):
    pdir = project_dir(project)
    os.makedirs(pdir, mode=0o700, exist_ok=True)
    os.chmod(pdir, 0o700)
    lock_path = os.path.join(pdir, ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lf:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def append_event(project, event):
    edir = events_dir(project)
    with locked(project):
        os.makedirs(edir, mode=0o700, exist_ok=True)
        os.chmod(edir, 0o700)
        ts_ns = time.time_ns()
        event_id = f"{ts_ns:020d}-{uuid.uuid4().hex[:8]}"
        payload = {"version": 1, "id": event_id, "ts": time.time(), **event}
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=edir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.chmod(tmp, 0o600)
                json.dump(payload, f, indent=2, sort_keys=True)
                f.write("\n")
            os.replace(tmp, os.path.join(edir, event_id + ".json"))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return payload


def read_events(project):
    edir = events_dir(project)
    if not os.path.isdir(edir):
        return [], 0
    files = sorted(f for f in os.listdir(edir) if f.endswith(".json") and not f.startswith("."))
    events = []
    skipped = 0
    for name in files:
        full = os.path.join(edir, name)
        try:
            with open(full, encoding="utf-8") as f:
                ev = json.load(f)
            if isinstance(ev, dict) and isinstance(ev.get("type"), str):
                events.append(ev)
            else:
                skipped += 1
        except (OSError, ValueError):
            skipped += 1
    return events, skipped


def fold_state(project):
    events, skipped = read_events(project)
    canonical, key = project_identity(project)
    state = {
        "project_key": key,
        "project_id": canonical,
        "goal": None,
        "plan_path": None,
        "base_sha": None,
        "branch": None,
        "tasks": [],
        "checkpoints": [],
        "latest_checkpoint": None,
        "event_count": len(events),
        "skipped_corrupt": skipped,
    }
    by_id = {}

    for ev in events:
        etype = ev.get("type")
        if etype == "run_init":
            if ev.get("goal"):
                state["goal"] = ev["goal"]
            if ev.get("plan_path"):
                state["plan_path"] = ev["plan_path"]
            if ev.get("base_sha"):
                state["base_sha"] = ev["base_sha"]
            if ev.get("branch"):
                state["branch"] = ev["branch"]
        elif etype == "task_created":
            tid = str(ev.get("task_id") or "").strip()
            if not tid or tid in by_id:
                continue
            task = {
                "id": tid,
                "title": ev.get("title") or "Untitled task",
                "owner": ev.get("owner") or "",
                "status": ev.get("status") or ("assigned" if ev.get("owner") else "open"),
                "files": list(ev.get("files") or []),
                "commits": [],
                "evidence": [],
                "notes": [],
                "blocked_reason": None,
                "updated_at": ev.get("ts"),
            }
            by_id[tid] = task
            state["tasks"].append(task)
        elif etype == "task_updated":
            tid = str(ev.get("task_id") or "").strip()
            task = by_id.get(tid)
            if not task:
                continue
            if ev.get("status") in TASK_STATUSES:
                task["status"] = ev["status"]
                if task["status"] != "blocked" and not ev.get("blocked_reason"):
                    task["blocked_reason"] = None
            if ev.get("owner") is not None:
                task["owner"] = ev["owner"]
            if ev.get("commit"):
                if ev["commit"] not in task["commits"]:
                    task["commits"].append(ev["commit"])
            if ev.get("evidence"):
                if ev["evidence"] not in task["evidence"]:
                    task["evidence"].append(ev["evidence"])
            if ev.get("note"):
                task["notes"].append({"text": ev["note"], "actor": ev.get("actor", ""), "ts": ev.get("ts")})
            if ev.get("blocked_reason"):
                task["blocked_reason"] = ev["blocked_reason"]
            task["updated_at"] = ev.get("ts")
        elif etype == "checkpoint":
            cp = {
                "id": ev.get("id"),
                "summary": ev.get("summary") or "",
                "next_step": ev.get("next_step") or "",
                "head_sha": ev.get("head_sha") or "",
                "actor": ev.get("actor") or "",
                "ts": ev.get("ts"),
            }
            state["checkpoints"].append(cp)
            state["latest_checkpoint"] = cp

    return state


def format_resume(state, project):
    head = git_capture(os.path.abspath(os.path.expanduser(project or ".")), "rev-parse", "--short", "HEAD") or "n/a"
    branch = git_capture(os.path.abspath(os.path.expanduser(project or ".")), "rev-parse", "--abbrev-ref", "HEAD") or state.get("branch") or "n/a"
    lines = [
        f"# Resume Briefing (project {state['project_key']})",
        f"- Goal: {state['goal'] or '(not initialized)'}",
        f"- Plan: {state['plan_path'] or '(none)'}",
        f"- Branch / HEAD: {branch} @ {head} (base: {state['base_sha'] or 'n/a'})",
    ]
    if state["latest_checkpoint"]:
        cp = state["latest_checkpoint"]
        lines.append(f"- Last checkpoint: {cp['summary']}")
        lines.append(f"- Next step: {cp['next_step']}")
    else:
        lines.append("- Last checkpoint: (none)")

    lines.append("")
    lines.append("## Tasks")
    if not state["tasks"]:
        lines.append("(no tasks recorded)")
    else:
        for t in state["tasks"]:
            owner = f" [{t['owner']}]" if t["owner"] else ""
            extras = []
            if t["commits"]:
                extras.append("commits=" + ",".join(c[:8] for c in t["commits"]))
            if t["evidence"]:
                extras.append("evidence=" + ",".join(e[:8] for e in t["evidence"]))
            if t["blocked_reason"]:
                extras.append("blocked=" + t["blocked_reason"])
            suffix = f" ({'; '.join(extras)})" if extras else ""
            lines.append(f"- {t['id']} [{t['status']}]{owner}: {t['title']}{suffix}")
    if state["skipped_corrupt"]:
        lines.append(f"\nNote: skipped {state['skipped_corrupt']} unreadable event file(s).")
    return "\n".join(lines)


def build_parser():
    p = argparse.ArgumentParser(description="Event-sourced task state and checkpoints")
    sub = p.add_subparsers(dest="cmd", required=True)

    init_p = sub.add_parser("init", help="initialize run metadata")
    init_p.add_argument("--project", default=".")
    init_p.add_argument("--goal", required=True)
    init_p.add_argument("--plan", default="")
    init_p.add_argument("--base", default="")
    init_p.add_argument("--branch", default="")
    init_p.add_argument("--actor", default="team-lead")

    task_p = sub.add_parser("task", help="manage tasks")
    task_sub = task_p.add_subparsers(dest="task_cmd", required=True)

    tc = task_sub.add_parser("create", help="create a task")
    tc.add_argument("--project", default=".")
    tc.add_argument("--id", required=True)
    tc.add_argument("--title", required=True)
    tc.add_argument("--owner", default="")
    tc.add_argument("--files", default="")
    tc.add_argument("--status", choices=TASK_STATUSES, default=None)
    tc.add_argument("--actor", default="team-lead")

    tu = task_sub.add_parser("update", help="update a task")
    tu.add_argument("--project", default=".")
    tu.add_argument("--id", required=True)
    tu.add_argument("--status", choices=TASK_STATUSES, default=None)
    tu.add_argument("--owner", default=None)
    tu.add_argument("--commit", default="")
    tu.add_argument("--evidence", default="")
    tu.add_argument("--note", default="")
    tu.add_argument("--blocked-reason", default="")
    tu.add_argument("--actor", default="team-lead")

    tl = task_sub.add_parser("list", help="list tasks")
    tl.add_argument("--project", default=".")
    tl.add_argument("--status", choices=TASK_STATUSES, default=None)
    tl.add_argument("--owner", default="")
    tl.add_argument("--json", action="store_true")

    cp = sub.add_parser("checkpoint", help="save a crash-resilient checkpoint")
    cp.add_argument("--project", default=".")
    cp.add_argument("--summary", required=True)
    cp.add_argument("--next", dest="next_step", required=True)
    cp.add_argument("--actor", default="team-lead")

    res = sub.add_parser("resume", help="print folded state for resuming work")
    res.add_argument("--project", default=".")
    res.add_argument("--json", action="store_true")

    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "init":
            path = os.path.abspath(os.path.expanduser(args.project))
            base = args.base or git_capture(path, "rev-parse", "HEAD") or ""
            branch = args.branch or git_capture(path, "rev-parse", "--abbrev-ref", "HEAD") or ""
            ev = append_event(args.project, {
                "type": "run_init",
                "goal": args.goal.strip(),
                "plan_path": args.plan.strip(),
                "base_sha": base,
                "branch": branch,
                "actor": args.actor,
            })
            print(json.dumps({"ok": True, "event_id": ev["id"], "base_sha": base, "branch": branch}))
            return 0

        if args.cmd == "task":
            if args.task_cmd == "create":
                state = fold_state(args.project)
                if any(t["id"] == args.id for t in state["tasks"]):
                    raise TaskStateError(f"task already exists: {args.id}")
                files = [f.strip() for f in args.files.split(",") if f.strip()]
                status = args.status or ("assigned" if args.owner else "open")
                ev = append_event(args.project, {
                    "type": "task_created",
                    "task_id": args.id.strip(),
                    "title": args.title.strip(),
                    "owner": args.owner.strip(),
                    "files": files,
                    "status": status,
                    "actor": args.actor,
                })
                print(json.dumps({"ok": True, "event_id": ev["id"], "task_id": args.id.strip()}))
                return 0

            if args.task_cmd == "update":
                state = fold_state(args.project)
                if not any(t["id"] == args.id for t in state["tasks"]):
                    raise TaskStateError(f"unknown task id: {args.id}")
                payload = {"type": "task_updated", "task_id": args.id.strip(), "actor": args.actor}
                if args.status is not None:
                    payload["status"] = args.status
                if args.owner is not None:
                    payload["owner"] = args.owner.strip()
                if args.commit:
                    payload["commit"] = args.commit.strip()
                if args.evidence:
                    payload["evidence"] = args.evidence.strip()
                if args.note:
                    payload["note"] = args.note.strip()
                if args.blocked_reason:
                    payload["blocked_reason"] = args.blocked_reason.strip()
                if len(payload) == 3:
                    raise TaskStateError("no task update fields provided")
                ev = append_event(args.project, payload)
                print(json.dumps({"ok": True, "event_id": ev["id"], "task_id": args.id.strip()}))
                return 0

            if args.task_cmd == "list":
                state = fold_state(args.project)
                tasks = [
                    t for t in state["tasks"]
                    if (not args.status or t["status"] == args.status)
                    and (not args.owner or t["owner"].lower() == args.owner.lower())
                ]
                if args.json:
                    print(json.dumps(tasks, indent=2))
                else:
                    if not tasks:
                        print("No tasks")
                    else:
                        for t in tasks:
                            owner = f" @{t['owner']}" if t["owner"] else ""
                            print(f"{t['id']} [{t['status']}]{owner}: {t['title']}")
                return 0

        if args.cmd == "checkpoint":
            path = os.path.abspath(os.path.expanduser(args.project))
            head = git_capture(path, "rev-parse", "HEAD") or ""
            ev = append_event(args.project, {
                "type": "checkpoint",
                "summary": args.summary.strip(),
                "next_step": args.next_step.strip(),
                "head_sha": head,
                "actor": args.actor,
            })
            print(json.dumps({"ok": True, "checkpoint_id": ev["id"], "head_sha": head}))
            return 0

        if args.cmd == "resume":
            state = fold_state(args.project)
            if args.json:
                print(json.dumps(state, indent=2))
            else:
                print(format_resume(state, args.project))
            return 0

    except (TaskStateError, OSError) as exc:
        print(f"task_state: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
