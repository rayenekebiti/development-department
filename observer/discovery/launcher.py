#!/usr/bin/env python3
"""Disposable team-lead launcher with fixed, sanitized lifecycle diagnostics."""
import json
import os
from pathlib import Path
import pty
import re
import select
import signal
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path("/home/rayene/development-department-hook-fixture")
TEMP_HOME = Path("/home/rayene/development-department-hook-home")
PROMPT = """Implement deterministic coupon support in this tiny Python repository.

Required workflow:
1. Use feature-planner to create a plan and pause for my plan approval.
2. After I approve, implement with feature-builder.
3. Use test-writer for independent additional tests after implementation.
4. Run code-reviewer for correctness and security-reviewer for security, even though this is a small local feature.
5. Perform final verification yourself after the last change.

Feature rules:
- Preserve Order.total_cents() with no argument and coupon=None or "" returning the subtotal.
- Add an optional coupon parameter to Order.total_cents.
- SAVE10 subtracts subtotal_cents // 10.
- TAKE500 subtracts 500, with the total never below zero.
- Any other nonempty coupon raises ValueError.
- Keep the implementation standard-library-only and approximately 3-4 files changed, including tests.
- Run python3 -m unittest discover -s tests -v after the final change.

Do not commit, push, add dependencies, access external services, or change .claude configuration."""
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
PATTERNS = {
    "missing_plugin": re.compile(r"plugin.{0,60}(not installed|not found|missing)", re.I),
    "missing_skill": re.compile(r"skill.{0,60}(not found|missing|unavailable)", re.I),
    "rate_limit": re.compile(r"rate.limit|usage limit", re.I),
    "provider_error": re.compile(r"overloaded|provider error|api error", re.I),
}
STARTUP_ERRORS = (
    ("invalid_arguments", re.compile(r"unknown option|invalid option|too many arguments|argument missing", re.I)),
    ("agent_not_found", re.compile(r"agent.{0,80}(not found|does not exist)|unknown agent", re.I)),
    ("authentication_required", re.compile(r"not logged in|please run /login|invalid api key|authentication failed", re.I)),
    ("oauth_refresh_error", re.compile(r"oauth.{0,80}(error|fail)|refresh.{0,40}token.{0,40}(error|fail)", re.I)),
    ("settings_error", re.compile(r"settings.{0,80}(invalid|error|failed)|failed.{0,40}settings", re.I)),
    ("mcp_config_error", re.compile(r"mcp.{0,80}(invalid|error|failed)", re.I)),
    ("network_error", re.compile(r"fetch failed|network error|econnreset|etimedout|enotfound", re.I)),
)


def classify_startup_error(text):
    for category, pattern in STARTUP_ERRORS:
        if pattern.search(text):
            return category
    return "unclassified_startup_error"


def trace_events(trace):
    try:
        lines = trace.read_text().splitlines()
    except FileNotFoundError:
        return []
    events = []
    for line in lines:
        try:
            events.append(json.loads(line).get("hook_event_name"))
        except (json.JSONDecodeError, AttributeError):
            return []
    return events


def classify_terminal_state(text):
    stripped = text.strip()
    if not stripped:
        return "no_output"
    states = (
        ("workspace_trust", r"trust.{0,80}(folder|directory)|(?:folder|directory).{0,80}trust"),
        ("onboarding_theme", r"text style|color theme|terminal theme|choose.{0,40}(theme|style)"),
        ("login_required", r"not logged in|please run /login|select login method"),
        ("model_selection", r"(?:select|choose).{0,40}model"),
        ("interactive_ready", r"\?\s+for shortcuts|esc.{0,30}interrupt|try ['\"]|what can i help"),
        ("permission_prompt", r"do you want to"),
        ("error_displayed", r"\berror\b|\bfailed\b|invalid api key"),
    )
    for state, pattern in states:
        if re.search(pattern, stripped, re.I | re.S):
            return state
    return "unclassified_output"


def clean(chunk):
    return ANSI.sub("", chunk.decode("utf-8", "replace").replace("\r", "\n"))


def main():
    run_dir = Path(os.environ.get("CLAUDE_DISCOVERY_RUN_DIR", ROOT / "observer" / "discovery" / "runs" / "step2"))
    run_dir.mkdir(parents=True, exist_ok=True)
    trace = run_dir / "events.jsonl"
    status_path = run_dir / "launcher-status.json"
    status = {
        "started_at": time.time(), "stages": ["launcher_started"], "trust_detected": False,
        "trust_sent": False, "onboarding_detected": False, "onboarding_sent": False,
        "approval_detected": False, "approval_sent": False,
        "permission_prompt_detected": False, "final_status": None, "exit_code": None,
        "outcome": "running", "startup_error_category": None, "terminal_state": "no_output",
        "observed_hook_events": [],
        "observed_hook_event_count": 0, "limitations": [],
    }

    def save():
        temporary = status_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(status, indent=2) + "\n")
        temporary.replace(status_path)

    def mark(stage):
        if stage not in status["stages"]:
            status["stages"].append(stage)
        save()

    argv = [
        "claude", "--agent", "team-lead", "--setting-sources", "project",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--permission-mode", "acceptEdits", "--allowedTools",
        "Agent,Read,Grep,Glob,Edit,Write,MultiEdit,AskUserQuestion,"
        "Bash(python3:*),Bash(git status:*),Bash(git diff:*),Bash(git show:*),Bash(git log:*),"
        "Bash(git ls-files:*),Bash(ls:*),Bash(pwd:*),Bash(mkdir:*),Bash(cat:*),Bash(find:*)",
        "--", PROMPT,
    ]
    env = os.environ.copy()
    env["HOME"] = str(TEMP_HOME)
    env["CLAUDE_CONFIG_DIR"] = str(TEMP_HOME / ".claude")
    env["CLAUDE_DISCOVERY_TRACE"] = str(trace)
    env["NO_COLOR"] = "1"
    save()
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(FIXTURE)
        os.execvpe(argv[0], argv, env)
    mark("process_spawned")

    started = time.monotonic()
    last_output = started
    recent = ""
    final_at = None
    exit_sent = False
    try:
        while True:
            now = time.monotonic()
            if now - started > 3600:
                status["outcome"] = "overall_timeout"
                os.kill(pid, signal.SIGTERM)
            elif now - last_output > 600 and not final_at:
                status["outcome"] = "idle_timeout"
                os.kill(pid, signal.SIGTERM)
            elif now - started > 30 and now - last_output > 10 and not trace.exists() and not final_at:
                status["outcome"] = "startup_idle_timeout"
                os.kill(pid, signal.SIGTERM)

            ready, _, _ = select.select([fd], [], [], 0.25)
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    chunk = b""
                if chunk:
                    last_output = now
                    recent = (recent + clean(chunk))[-20000:]
                    status["terminal_state"] = classify_terminal_state(recent)
                    save()
                    for category, pattern in PATTERNS.items():
                        if pattern.search(recent) and category not in status["limitations"]:
                            status["limitations"].append(category)
                            save()
                    lower = recent.lower()
                    if status["terminal_state"] == "onboarding_theme" and not status["onboarding_sent"]:
                        status["onboarding_detected"] = True
                        mark("onboarding_detected")
                    if now - started < 60 and "trust" in lower and ("folder" in lower or "directory" in lower):
                        status["trust_detected"] = True
                        mark("workspace_trust_detected")
                    if "do you want to" in lower and not status["permission_prompt_detected"]:
                        status["permission_prompt_detected"] = True
                        save()
                    if (not status["approval_sent"] and "plan" in lower and "approve" in lower
                            and any(word in lower for word in ("change something", "revise", "stop"))):
                        status["approval_detected"] = True
                        mark("plan_approval_detected")
                    match = re.search(r"STATUS:\s*(VERIFIED|NEEDS YOU|BLOCKED)\b", recent, re.I)
                    if match and not final_at:
                        status["final_status"] = match.group(1).upper()
                        status["outcome"] = "workflow_finished"
                        final_at = now
                        mark("workflow_finished")
                else:
                    break

            if status["onboarding_detected"] and not status["onboarding_sent"] and now - last_output > 1.5:
                os.write(fd, b"\r")
                status["onboarding_sent"] = True
                recent = ""
                mark("onboarding_confirmed")
            elif status["trust_detected"] and not status["trust_sent"] and now - last_output > 1.5:
                os.write(fd, b"\r")
                status["trust_sent"] = True
                recent = ""
                mark("workspace_trust_confirmed")
            elif status["approval_detected"] and not status["approval_sent"] and now - last_output > 1.5:
                os.write(fd, b"\r")
                status["approval_sent"] = True
                recent = ""
                mark("plan_approval_confirmed")
            if final_at and not exit_sent and now - final_at > 2:
                os.write(fd, b"/exit\r")
                exit_sent = True
            waited, child_status = os.waitpid(pid, os.WNOHANG)
            if waited:
                status["exit_code"] = os.waitstatus_to_exitcode(child_status)
                break
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        if status["exit_code"] is None:
            try:
                _, child_status = os.waitpid(pid, 0)
                status["exit_code"] = os.waitstatus_to_exitcode(child_status)
            except ChildProcessError:
                pass
        events = trace_events(trace)
        status["observed_hook_event_count"] = len(events)
        status["observed_hook_events"] = sorted({event for event in events if event})
        if "SessionStart" in events:
            mark("session_started")
        if "UserPromptSubmit" in events:
            mark("first_prompt_submitted")
        if status["outcome"] == "running":
            status["outcome"] = "process_exited"
        if status["exit_code"] and "session_started" not in status["stages"]:
            status["startup_error_category"] = classify_startup_error(recent)
        mark("process_exited")
        status["finished_at"] = time.time()
        save()
    print(json.dumps(status))
    return status["exit_code"] or 0


if __name__ == "__main__":
    sys.exit(main())
