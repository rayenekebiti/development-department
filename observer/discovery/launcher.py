#!/usr/bin/env python3
"""Headless controlled team-lead run with fixed, sanitized lifecycle diagnostics.

The earlier launcher drove the interactive terminal UI under a temporary HOME. A fresh config
directory shows first-run onboarding and login screens before any session exists, so no hook ever
ran. This launcher uses print mode instead: no onboarding or trust screens, and hook state is isolated
with the variables the hooks already honor.

Isolation, in layers. The boundary is Claude Code's Bash sandbox (bubblewrap), enabled fail closed in
the generated settings: test code and every other command run with the real HOME and the user runtime
directory unreadable, writes only to the fixture and the hook state, and no network. If the sandbox
cannot start, Bash does not run. Under it: a throwaway HOME holding only this checkout's hooks and a
minimal allowlisted environment (these change $HOME and what is inherited; they are not a boundary), an
exact-command Bash allowlist, deny rules for the file tools (Read/Edit cover Grep/Glob/Write; they do
not cover Bash), a PreToolUse guard (command_guard.py) that allows only the commands below (git with listed
subcommands and options, pwd, the test command, the evidence runner with `--cwd` inside the fixture), and no file-edit rule beyond what acceptEdits allows in
the working directory. It authenticates with a long-lived token from the environment
(CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`, or ANTHROPIC_API_KEY). The operator's OAuth login
file is never read or copied: a copied refresh token can rotate underneath the real session. Without a
token variable the launcher stops before starting the CLI.

Only fixed categories, identifiers, counts and hashes are persisted. Model output, prompts, tool
input/output and stderr text are inspected in memory and discarded.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

DISCOVERY = Path(__file__).resolve().parent
ROOT = DISCOVERY.parents[1]
FIXTURE_TEMPLATE = DISCOVERY / "fixture"
FIXTURE_ID = "coupon-order-v1"
WORKFLOW_ID = "team-lead-full"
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

Local commits on a feature branch and on temporary agent branches are allowed. Do not push, add
dependencies, access external services, or change .claude configuration."""
APPROVAL = ("I approve the plan as written. Continue the approved workflow: build, independent tests, "
            "both reviews and final verification. Do not push.")
MAX_INVOCATIONS = 3  # the request plus at most two operator replies
INVOCATION_TIMEOUT = 75 * 60
OVERALL_TIMEOUT = 150 * 60
BUDGET_USD = "20"
PROBE_EVENTS = (
    "SessionStart", "InstructionsLoaded", "UserPromptSubmit", "PreToolUse", "PermissionRequest",
    "PostToolUse", "PostToolUseFailure", "PermissionDenied", "Notification", "SubagentStart",
    "SubagentStop", "Stop", "StopFailure", "PreCompact", "PostCompact", "SessionEnd",
)
TEST_COMMAND = "python3 -m unittest discover -s tests -v"
# The fixture's test command as models actually spell it; each is an exact rule, never a prefix.
TEST_COMMANDS = (TEST_COMMAND, "python3 -m unittest discover -s tests",
                 "python3 -I -m unittest discover -s tests -v", "python3 -I -m unittest discover -s tests")
EVIDENCE_RUNNER = 'python3 -I "$HOME"/.claude/hooks/team/verification.py'
# Prefix rules accept any later option; command_guard.py only passes the options it lists per subcommand
# (so not --output, -c, --ext-diff, --no-index, -C, --git-dir or abbreviations like --out), and the
# Bash sandbox blocks writes outside the fixture.
GIT_RULES = (
    "git status:*", "git diff:*", "git show:*", "git log:*", "git ls-files:*", "git rev-parse:*",
    "git merge-base:*", "git branch:*", "git checkout:*", "git switch:*", "git add:*", "git commit:*",
    "git cherry-pick:*", "git worktree list:*", "git worktree remove:*",
)


def bash_rules(home):
    """Exact commands for anything that runs code: the fixture's test command, alone or wrapped in the
    team's evidence runner. No interpreter, find, cd, echo or shell-utility prefixes; Read, Grep and
    Glob cover inspection. `finalize` takes only evidence ids, --cwd and --require-ci, so it is the one
    runner prefix. Claude Code expands $HOME before matching a prefix rule (an exact rule matches the
    command as written), so that prefix names the throwaway HOME literally."""
    return (
        *TEST_COMMANDS,
        *(f"{EVIDENCE_RUNNER} run --kind test -- {command}" for command in TEST_COMMANDS),
        f"python3 -I {home}/.claude/hooks/team/verification.py finalize:*",
        *GIT_RULES, "pwd",
    )


def allowed_tools(home):
    """No bare Edit/Write/MultiEdit: those would allow writes anywhere (the throwaway HOME's hooks, the
    evidence store, /tmp). acceptEdits already allows edits inside the working directory."""
    return ",".join(["Agent", "Read", "Grep", "Glob", "AskUserQuestion"]
                    + [f"Bash({rule})" for rule in bash_rules(home)])
# Variables passed to the CLI; everything else (agent sockets, keyring bus, tokens for other services,
# XDG paths into the real HOME, host Claude Code session variables) is dropped.
PASSED_VARIABLES = (
    "PATH", "LANG", "LANGUAGE", "TZ", "TERM", "TMPDIR", "USER", "LOGNAME", "SHELL",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
)
STATUS_LINE = re.compile(r"STATUS:\s*\**\s*(VERIFIED|IN PROGRESS|NEEDS YOU|BLOCKED)\b", re.I)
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
# Names only: their presence changes which credential the CLI uses. Values are never read.
AUTH_VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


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
    """Fixed categories for interactive terminal text (kept for the pre-fix launch report)."""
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


def final_status(text):
    """The STATUS marker on the last non-empty line only; never the text around it."""
    lines = [line for line in (text or "").splitlines() if line.strip()]
    match = STATUS_LINE.search(lines[-1]) if lines else None
    return match.group(1).upper() if match else None


def numbers(value):
    return {k: v for k, v in (value or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def summarize_stream(stdout):
    """Reduce stream-json output to message-type counts and allowlisted init/result fields."""
    summary = {"message_types": {}, "malformed_lines": 0, "init": None, "result": None}
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            summary["malformed_lines"] += 1
            continue
        if not isinstance(message, dict):
            summary["malformed_lines"] += 1
            continue
        kind = str(message.get("type"))
        if isinstance(message.get("subtype"), str):
            kind += "/" + message["subtype"]
        summary["message_types"][kind] = summary["message_types"].get(kind, 0) + 1
        if kind == "system/init":
            agents = message.get("agents") if isinstance(message.get("agents"), list) else []
            summary["init"] = {
                "session_id": message.get("session_id"),
                "model": message.get("model"),
                "permission_mode": message.get("permissionMode"),
                "claude_code_version": message.get("claude_code_version"),
                "tool_count": len(message.get("tools") or []),
                "agent_names": sorted(a for a in agents if isinstance(a, str)),
                "skill_count": len(message.get("skills") or []),
                "plugin_count": len(message.get("plugins") or []),
                "mcp_server_count": len(message.get("mcp_servers") or []),
            }
        elif message.get("type") == "result":
            denials = message.get("permission_denials") or []
            summary["result"] = {
                "subtype": message.get("subtype"),
                "is_error": message.get("is_error"),
                "session_id": message.get("session_id"),
                "num_turns": message.get("num_turns"),
                "duration_ms": message.get("duration_ms"),
                "duration_api_ms": message.get("duration_api_ms"),
                "total_cost_usd": message.get("total_cost_usd"),
                "usage": numbers(message.get("usage")),
                "final_status": final_status(message.get("result") if isinstance(message.get("result"), str) else ""),
                "permission_denial_count": len(denials),
                "denied_tool_names": sorted({d.get("tool_name") for d in denials
                                             if isinstance(d, dict) and isinstance(d.get("tool_name"), str)}),
            }
    return summary


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sha256_tree(root):
    digest = hashlib.sha256()
    for path in sorted(p for p in Path(root).rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(str(path.relative_to(root)).encode() + b"\0" + sha256_file(path).encode() + b"\n")
    return digest.hexdigest()


def observer_settings():
    """Probe on every event, plus the repository's own hook snippet, unchanged."""
    snippet = json.loads((ROOT / "settings" / "settings-snippet.json").read_text())
    probe = {"hooks": [{"type": "command", "timeout": 10,
                        "command": "python3 -I " + shlex.quote(str(DISCOVERY / "probe.py"))}]}
    hooks = {event: [probe] for event in PROBE_EVENTS}
    for event, groups in snippet["hooks"].items():
        hooks.setdefault(event, []).extend(groups)
    guard = {"matcher": "Bash", "hooks": [{"type": "command", "timeout": 10,
                                           "command": "python3 -I " + shlex.quote(str(DISCOVERY / "command_guard.py"))}]}
    hooks.setdefault("PreToolUse", []).append(guard)
    return {"worktree": snippet["worktree"], "hooks": hooks}


SANDBOX_PLACEHOLDERS = (".bash_profile", ".bashrc", ".gitconfig", ".gitmodules", ".idea", ".mcp.json",
                        ".profile", ".ripgreprc", ".vscode", ".zprofile", ".zshrc")


def runtime_dir():
    return Path(f"/run/user/{os.getuid()}")


def sandbox_settings(home, state):
    """Claude Code's Bash sandbox (bubblewrap on Linux) as the filesystem boundary for test code and any
    command the agents run. Fail closed: if the sandbox cannot start, Bash does not run unsandboxed.
    The real HOME and the user runtime directory (keyring, D-Bus, agent sockets) are unreadable; writes
    go only to the working directory and the hook state; the network is cut. allowAllUnixSockets is set
    because bubblewrap's seccomp step fails on this kernel's default socket filter (checked live)."""
    return {
        "enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": False,
        "allowUnsandboxedCommands": False,
        "network": {"allowAllUnixSockets": True},
        "filesystem": {"denyRead": [str(home), str(runtime_dir())], "allowWrite": [str(state)]},
    }


def real_home():
    return Path(os.path.expanduser("~")).resolve()


def within(path, parent):
    path, parent = Path(path).resolve(), Path(parent).resolve()
    return path == parent or parent in path.parents


def denied_tools(home):
    """Deny the file tools access to the operator's HOME; Read rules also cover Grep and Glob."""
    absolute = "/" + str(home).lstrip("/")
    return ",".join(f"{tool}(/{absolute}/**)" for tool in ("Read", "Edit"))


def prepare_home(path, hooks=ROOT / "hooks"):
    """A throwaway HOME holding only this checkout's hooks at their installed path."""
    target = path / ".claude" / "hooks" / "team"
    path.mkdir(mode=0o700)
    target.mkdir(parents=True)
    for source in sorted(Path(hooks).glob("*.py")):
        shutil.copy2(source, target / source.name)
    return path


def launch_env(source, home, extra):
    """The CLI's environment: allowlisted names, the token variables, and HOME/XDG in the throwaway HOME."""
    env = {key: value for key, value in source.items()
           if key in PASSED_VARIABLES or key in AUTH_VARIABLES or key.startswith("LC_")}
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "DISABLE_AUTOUPDATER": "1",
        "NO_COLOR": "1",
    })
    env.update(extra)
    return env


def git(*args, cwd=ROOT):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def prepare_fixture(path):
    """A fresh committed copy of the fixture with the repository's current agent definitions."""
    shutil.copytree(FIXTURE_TEMPLATE, path, ignore=shutil.ignore_patterns("__pycache__"))
    agents = path / ".claude" / "agents"
    agents.mkdir(parents=True)
    for source in sorted((ROOT / "agents").glob("*.md")):
        shutil.copy2(source, agents / source.name)
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.name", "Observer Fixture", cwd=path)
    git("config", "user.email", "fixture@example.invalid", cwd=path)
    git("config", "commit.gpgsign", "false", cwd=path)
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "fixture baseline", cwd=path)
    # The Bash sandbox drops empty placeholder files for the paths it protects into the working
    # directory; keep them out of the agents' `git add -A`.
    with open(path / ".git" / "info" / "exclude", "a") as exclude:
        exclude.write("\n".join(SANDBOX_PLACEHOLDERS) + "\n")
    return git("rev-parse", "HEAD", cwd=path)


def version(argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def invoke(argv, cwd, env, timeout):
    started = time.time()
    record = {"started_at": started, "exit_code": None, "timed_out": False}
    try:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError:
        record.update(finished_at=time.time(), spawn_error="process_spawn_failed")
        return record
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
        record["timed_out"] = True
    record["exit_code"] = process.returncode
    record["finished_at"] = time.time()
    record["stream"] = summarize_stream(stdout)
    record["stderr_line_count"] = len(stderr.splitlines())
    record["stderr_categories"] = sorted(name for name, pattern in PATTERNS.items() if pattern.search(stderr))
    if process.returncode and not record["stream"]["result"]:
        record["startup_error_category"] = classify_startup_error(stderr)
    return record


def main():
    started = time.time()
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"run-{stamp}-{uuid.uuid4().hex[:8]}"
    run_dir = Path(os.environ.get("CLAUDE_DISCOVERY_RUN_DIR", DISCOVERY / "runs" / run_id))
    home = real_home()
    claude = shutil.which("claude") or "claude"
    run_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(run_dir, 0o700)
    trace = run_dir / "events.jsonl"
    status_path = run_dir / "run.json"
    settings = observer_settings()
    settings_path = run_dir / "observer-settings.json"
    settings_text = json.dumps(settings, indent=2, sort_keys=True) + "\n"
    status = {
        "run_id": run_id, "workflow_id": WORKFLOW_ID, "fixture_id": FIXTURE_ID,
        "started_at": started, "stages": ["launcher_started"], "outcome": "running",
        "source": {
            "revision": git("rev-parse", "HEAD"),
            "dirty_paths": len(git("status", "--porcelain").splitlines()),
        },
        "configuration": {
            "observer_settings_sha256": hashlib.sha256(settings_text.encode()).hexdigest(),
            "probe_sha256": sha256_file(DISCOVERY / "probe.py"),
            "launcher_sha256": sha256_file(Path(__file__)),
            "agents_sha256": sha256_tree(ROOT / "agents"),
            "fixture_template_sha256": sha256_tree(FIXTURE_TEMPLATE),
            "hooks_source": "this checkout's hooks/*.py, copied into the throwaway HOME",
            "hooks_sha256": sha256_tree(ROOT / "hooks"),
            "setting_sources": "project", "permission_mode": "acceptEdits",
            "permission_prompts": "none", "max_budget_usd_per_invocation": BUDGET_USD,
            "allowed_tools": allowed_tools("<throwaway HOME>").split(","),
            "denied_tools": ["Read(<real HOME>/**)", "Edit(<real HOME>/**)"],
            "command_guard_sha256": sha256_file(DISCOVERY / "command_guard.py"),
            "bash_sandbox": sandbox_settings("<real HOME>", "<hook state>"),
        },
        "environment": {
            "os": platform.system(), "kernel": platform.release(), "python": platform.python_version(),
            "claude": version([claude, "--version"]), "git": version(["git", "--version"]),
            "home_isolation": ("throwaway HOME holding only the repository hooks, allowlisted environment, "
                               "token authentication (real login never read or copied): these change $HOME "
                               "and what is inherited, they are not a filesystem boundary. The boundary is "
                               "the Claude Code Bash sandbox (bubblewrap, fail closed): the real HOME and "
                               "the user runtime directory are unreadable, writes go only to the fixture "
                               "and the hook state, no network. Read/Edit deny rules cover the file tools only"),
            "auth_variables_present": [name for name in AUTH_VARIABLES if os.environ.get(name)],
            "container_sandbox": "not used (no Docker); Bash sandbox with failIfUnavailable instead",
        },
        "invocations": [],
    }

    def save():
        temporary = status_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(status, indent=2) + "\n")
        temporary.replace(status_path)

    def mark(stage):
        if stage not in status["stages"]:
            status["stages"].append(stage)
        save()

    def stop(outcome, category, message):
        status.update(outcome=outcome, failure_category=category, finished_at=time.time())
        save()
        print(message, file=sys.stderr)
        print(json.dumps({"run_id": run_id, "outcome": outcome}))
        return 1

    if not status["environment"]["auth_variables_present"]:
        return stop("auth_token_required", "AUTHENTICATION",
                    "Set CLAUDE_CODE_OAUTH_TOKEN (create it with `claude setup-token`) or ANTHROPIC_API_KEY. "
                    "The run uses a throwaway HOME and never reads or copies the operator's login.")
    fixture_parent = Path(os.environ.get("CLAUDE_DISCOVERY_FIXTURE_PARENT") or tempfile.mkdtemp(
        prefix="development-department-observer-"))
    if within(fixture_parent, home) or within(fixture_parent, runtime_dir()):
        return stop("fixture_parent_inside_home", "CONFIGURATION",
                    "The fixture must live outside HOME and the user runtime directory: the run is denied both.")
    fixture_parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(fixture_parent, 0o700)
    fixture = fixture_parent / run_id
    try:
        status["fixture"] = {"path": str(fixture), "base_commit": prepare_fixture(fixture),
                             "hook_state_path": str(fixture_parent / (run_id + "-hook-state"))}
    except (OSError, subprocess.CalledProcessError):
        status["outcome"] = "fixture_setup_failed"
        status["failure_category"] = "FIXTURE"
        status["finished_at"] = time.time()
        save()
        print(json.dumps({"run_id": run_id, "outcome": status["outcome"]}))
        return 1
    mark("fixture_prepared")

    # The team's evidence runner keeps command lines and output tails; keep that state with the
    # disposable fixture, outside the repository, so the run directory holds only sanitized files.
    state = fixture_parent / (run_id + "-hook-state")
    state.mkdir(mode=0o700)
    throwaway_home = prepare_home(fixture_parent / (run_id + "-home"))
    status["fixture"]["home_path"] = str(throwaway_home)
    # A per-run temp dir: the shared /tmp/claude-<uid> stays writable from the sandbox otherwise.
    tmp = fixture_parent / (run_id + "-tmp")
    tmp.mkdir(mode=0o700)
    # The sandbox needs the hook state path, so the settings file is written here, not earlier.
    settings["sandbox"] = sandbox_settings(home, state)
    settings_path.write_text(json.dumps(settings, indent=2, sort_keys=True) + "\n")
    # Built from an allowlist: a launcher started inside another Claude Code session would otherwise
    # pass on that host's session variables, and any shell passes agent sockets and XDG paths.
    env = launch_env(os.environ, throwaway_home, {
        "CLAUDE_DISCOVERY_TRACE": str(trace),
        "TEAM_LOOP_STATE_DIR": str(state / "team-loop"),
        "CLAUDE_TEAM_EVIDENCE_DIR": str(state / "verification"),
        "OBSERVER_FIXTURE_ROOT": str(fixture),
        "CLAUDE_CODE_TMPDIR": str(tmp), "TMPDIR": str(tmp),
    })
    status["environment"]["passed_variable_names"] = sorted(env)
    status["environment"]["inherited_variables_dropped"] = len(set(os.environ) - set(env))
    session_id = str(uuid.uuid4())
    status["session_id"] = session_id
    base = [
        claude, "-p", "--agent", "team-lead", "--setting-sources", "project",
        "--settings", str(settings_path), "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--permission-mode", "acceptEdits", "--permission-prompts", "none",
        "--allowedTools", allowed_tools(throwaway_home), "--disallowedTools", denied_tools(home),
        "--max-budget-usd", BUDGET_USD,
        "--output-format", "stream-json", "--verbose",
    ]
    prompt = PROMPT
    for number in range(MAX_INVOCATIONS):
        remaining = OVERALL_TIMEOUT - (time.time() - started)
        if remaining <= 60:
            status["outcome"] = "overall_timeout"
            break
        resume = ["--session-id", session_id] if number == 0 else ["--resume", session_id]
        mark(f"invocation_{number + 1}_started")
        record = invoke(base + resume + ["--", prompt], fixture, env, min(INVOCATION_TIMEOUT, remaining))
        record["input"] = "request" if number == 0 else "fixed_plan_approval"
        status["invocations"].append(record)
        mark(f"invocation_{number + 1}_finished")
        result = (record.get("stream") or {}).get("result") or {}
        if record.get("spawn_error"):
            status["outcome"], status["failure_category"] = "spawn_failed", "PROCESS_SPAWN"
            break
        if record["timed_out"]:
            status["outcome"], status["failure_category"] = "invocation_timeout", "TIMEOUT"
            break
        if record["exit_code"] or not result:
            status["outcome"] = "process_failed"
            break
        if result.get("final_status") == "NEEDS YOU" and number + 1 < MAX_INVOCATIONS:
            prompt = APPROVAL
            continue
        status["outcome"] = "workflow_returned"
        break
    else:
        status["outcome"] = "invocation_limit_reached"

    events = trace_events(trace)
    status["observed_hook_event_count"] = len(events)
    status["observed_hook_events"] = sorted({event for event in events if event})
    if "SessionStart" in events:
        mark("session_started")
    if trace.exists():
        status["trace_sha256"] = sha256_file(trace)
        try:
            sys.path.insert(0, str(DISCOVERY))
            from correlate import correlate, read_trace
            correlations = correlate(*read_trace(trace))
            (run_dir / "correlations.json").write_text(json.dumps(correlations, indent=2) + "\n")
            status["correlation_summary"] = correlations["summary"]
        except (ValueError, KeyError):
            status["correlation_summary"] = "correlation_failed"
    status["final_status"] = ((status["invocations"][-1].get("stream") or {}).get("result") or {}).get(
        "final_status") if status["invocations"] else None
    status["finished_at"] = time.time()
    mark("launcher_finished")
    print(json.dumps({"run_id": run_id, "outcome": status["outcome"], "final_status": status["final_status"],
                      "hook_events": status["observed_hook_event_count"]}))
    return 0 if status["outcome"] == "workflow_returned" else 1


if __name__ == "__main__":
    sys.exit(main())
