#!/usr/bin/env python3
"""End-to-end integration tests covering both Claude and Antigravity (agy) runtimes.

Exercises:
1. Claude installer (`install.sh --no-plugins`) in an isolated temp HOME,
   including settings.json merge, file installation, idempotency, and backups.
2. Antigravity installer (`install-agy.sh`) in an isolated temp HOME with a
   mocked `agy` CLI shim, verifying the bundled plugin layout and validation call.
3. Antigravity hook chain (`agy_readonly_guard.py`, `agy_live_key_guard.py`,
   `agy_evidence_gate.py`) executed as real subprocesses from an installed bundle
   against a temporary Git repository, plus Langfuse 207/500 fail-open behavior.
4. Verification + GitHub CI gate (`hooks/verification.py run` + `finalize --require-ci`)
   against a temporary Git repository with a mocked `gh` CLI shim.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import warnings

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.mocks import FakeBinDir, MockLangfuseServer, TempGitRepo  # noqa: E402

EVIDENCE_RE = re.compile(r"\bEVIDENCE:\s*([0-9a-f]{32})\b")
FINALIZED_RE = re.compile(r"\bFINALIZED:\s*([0-9a-f]{32})\b")


def _isolated_env(home_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    for var in (
        "CLAUDE_TEAM_EVIDENCE_DIR",
        "AGY_ROLE_STATE_DIR",
        "TEAM_LOOP_STATE_DIR",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
    ):
        env.pop(var, None)
    if extra:
        env.update(extra)
    return env


def _run_agy_hook(
    hooks_dir: Path,
    script_name: str,
    payload: dict[str, object] | str,
    *,
    env: dict[str, str],
    cwd: Path,
    args: list[str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    cmd = [sys.executable, "-I", str(hooks_dir / script_name), *(args or [])]
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(
        cmd,
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        cwd=str(cwd),
        check=False,
    )
    parsed = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc, parsed


def _make_gh_shim(
    *,
    expected_repo: str,
    check_runs: list[dict[str, object]],
    statuses: list[dict[str, object]] | None = None,
    combined_state: str = "pending",
) -> str:
    """Build a Python CLI shim for `gh api` returning configured check-runs and statuses."""
    runs_json = json.dumps({"total_count": len(check_runs), "check_runs": check_runs})
    status_json = json.dumps({"state": combined_state, "statuses": statuses or []})
    return (
        f"#!{sys.executable}\n"
        "import sys\n"
        f"EXPECTED_REPO = {expected_repo!r}\n"
        f"RUNS_PAYLOAD = {runs_json!r}\n"
        f"STATUS_PAYLOAD = {status_json!r}\n"
        "if len(sys.argv) >= 3 and sys.argv[1] == 'api':\n"
        "    endpoint = sys.argv[2]\n"
        "    if not endpoint.startswith(f'repos/{EXPECTED_REPO}/commits/'):\n"
        "        sys.stderr.write(f'unexpected endpoint: {endpoint}\\n')\n"
        "        sys.exit(1)\n"
        "    if '/check-runs' in endpoint:\n"
        "        sys.stdout.write(RUNS_PAYLOAD)\n"
        "        sys.exit(0)\n"
        "    if '/status' in endpoint:\n"
        "        sys.stdout.write(STATUS_PAYLOAD)\n"
        "        sys.exit(0)\n"
        "sys.stderr.write(f'unexpected gh invocation: {sys.argv[1:]}\\n')\n"
        "sys.exit(1)\n"
    )


class TestClaudeInstallerE2E(unittest.TestCase):
    """End-to-end tests for `install.sh --no-plugins` in an isolated temp HOME."""

    def test_install_sh_installs_assets_merges_settings_and_is_idempotent_with_backups(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dd-e2e-claude-home-") as tmp_home_str:
            tmp_home = Path(tmp_home_str)
            claude_dir = tmp_home / ".claude"
            claude_dir.mkdir(parents=True, exist_ok=True)

            # Seed pre-existing user settings to verify non-destructive merge and backup.
            settings_path = claude_dir / "settings.json"
            settings_path.write_text(
                json.dumps({"theme": "dark", "customFlag": True}, indent=2) + "\n",
                encoding="utf-8",
            )

            with FakeBinDir({"codegraph": "exit 0"}) as fake_bin:
                env = fake_bin.env(_isolated_env(tmp_home))

                first = subprocess.run(
                    ["bash", str(REPO_ROOT / "install.sh"), "--no-plugins"],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(first.returncode, 0, msg=first.stdout + first.stderr)
                self.assertIn("Plugins skipped (--no-plugins)", first.stdout)

                # Verify agents, tools, and hooks were installed and match repository files.
                expected_agents = sorted(p.name for p in (REPO_ROOT / "agents").glob("*.md"))
                installed_agents = sorted(p.name for p in (claude_dir / "agents").glob("*.md"))
                self.assertEqual(installed_agents, expected_agents)

                expected_tools = sorted(p.name for p in (REPO_ROOT / "tools").glob("*.py"))
                installed_tools = sorted(
                    p.name for p in (claude_dir / "tools" / "development-department").glob("*.py")
                )
                self.assertEqual(installed_tools, expected_tools)
                for tool_file in (claude_dir / "tools" / "development-department").glob("*.py"):
                    self.assertTrue(tool_file.stat().st_mode & stat.S_IXUSR, msg=str(tool_file))

                expected_hooks = sorted(p.name for p in (REPO_ROOT / "hooks").glob("*.py"))
                installed_hooks = sorted(p.name for p in (claude_dir / "hooks" / "team").glob("*.py"))
                self.assertEqual(installed_hooks, expected_hooks)
                for hook_file in (claude_dir / "hooks" / "team").glob("*.py"):
                    self.assertTrue(hook_file.stat().st_mode & stat.S_IXUSR, msg=str(hook_file))

                # Verify settings.json merge preserved user keys and added snippet hooks + worktree.baseRef.
                merged = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(merged.get("theme"), "dark")
                self.assertIs(merged.get("customFlag"), True)
                self.assertEqual(merged.get("worktree", {}).get("baseRef"), "head")

                snippet = json.loads(
                    (REPO_ROOT / "settings" / "settings-snippet.json").read_text(encoding="utf-8")
                )
                for event_name, groups in snippet["hooks"].items():
                    self.assertIn(event_name, merged["hooks"])
                    self.assertEqual(len(merged["hooks"][event_name]), len(groups))

                # Verify ponytail config was initialized to off.
                ponytail_cfg = json.loads(
                    (tmp_home / ".config" / "ponytail" / "config.json").read_text(encoding="utf-8")
                )
                self.assertEqual(ponytail_cfg.get("defaultMode"), "off")

                # Modify an installed agent file to verify backup on replacement during second run.
                target_agent = claude_dir / "agents" / "team-lead.md"
                target_agent.write_text("# modified locally\n", encoding="utf-8")

                second = subprocess.run(
                    ["bash", str(REPO_ROOT / "install.sh"), "--no-plugins"],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(second.returncode, 0, msg=second.stdout + second.stderr)
                self.assertIn("added 0 hook group(s)", second.stdout)

                # Settings must be idempotent (no duplicate hook groups).
                merged_after = json.loads(settings_path.read_text(encoding="utf-8"))
                for event_name, groups in snippet["hooks"].items():
                    self.assertEqual(len(merged_after["hooks"][event_name]), len(groups))

                # Modified agent must be restored to repo content and backed up.
                self.assertEqual(
                    target_agent.read_text(encoding="utf-8"),
                    (REPO_ROOT / "agents" / "team-lead.md").read_text(encoding="utf-8"),
                )
                backup_dirs = list((claude_dir / "backups").glob("development-department-*"))
                self.assertGreaterEqual(len(backup_dirs), 1)
                self.assertTrue(
                    any((b / "settings.json").is_file() for b in backup_dirs),
                    msg="Expected settings.json backup",
                )
                self.assertTrue(
                    any((b / "agents" / "team-lead.md").is_file() for b in backup_dirs),
                    msg="Expected replaced agents/team-lead.md backup",
                )


class TestAgyInstallerE2E(unittest.TestCase):
    """End-to-end tests for `install-agy.sh` in an isolated temp HOME."""

    def test_install_agy_sh_bundles_plugin_and_invokes_agy_validate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dd-e2e-agy-home-") as tmp_home_str:
            tmp_home = Path(tmp_home_str)
            plugin_dest = tmp_home / ".gemini" / "config" / "plugins" / "development-department"

            with FakeBinDir({"agy": "echo 'plugin valid'\nexit 0"}) as fake_bin:
                env = fake_bin.env(_isolated_env(tmp_home))

                proc = subprocess.run(
                    ["bash", str(REPO_ROOT / "install-agy.sh")],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                self.assertIn("plugin valid", proc.stdout)

                # Verify bundled plugin directory layout.
                plugin_meta = json.loads((plugin_dest / "plugin.json").read_text(encoding="utf-8"))
                self.assertEqual(plugin_meta.get("name"), "development-department")

                hooks_cfg = json.loads((plugin_dest / "hooks.json").read_text(encoding="utf-8"))
                for group in ("readonly-guard", "live-key-guard", "evidence-gate", "team-loop"):
                    self.assertIn(group, hooks_cfg)

                self.assertTrue((plugin_dest / "rules" / "AGENTS.md").is_file())

                expected_agents = sorted(p.name for p in (REPO_ROOT / "agy-plugin" / "agents").glob("*.md"))
                installed_agents = sorted(p.name for p in (plugin_dest / "agents").glob("*.md"))
                self.assertEqual(installed_agents, expected_agents)

                expected_hooks = sorted(
                    {p.name for p in (REPO_ROOT / "agy-plugin" / "hooks").glob("*.py")}
                    | {
                        "verification.py",
                        "live_key_guard.py",
                        "format_if_configured.py",
                        "team_loop.py",
                        "readonly_guard.py",
                        "evidence_gate.py",
                        "langfuse_trace.py",
                    }
                )
                installed_hooks = sorted(p.name for p in (plugin_dest / "hooks").glob("*.py"))
                self.assertEqual(installed_hooks, expected_hooks)
                for hook_file in (plugin_dest / "hooks").glob("*.py"):
                    self.assertTrue(hook_file.stat().st_mode & stat.S_IXUSR, msg=str(hook_file))

                expected_tools = sorted(p.name for p in (REPO_ROOT / "tools").glob("*.py"))
                installed_tools = sorted(p.name for p in (plugin_dest / "tools").glob("*.py"))
                self.assertEqual(installed_tools, expected_tools)

                # Verify install-agy.sh invoked `agy plugin validate <PLUGIN_DEST> --strict`.
                agy_calls = fake_bin.calls("agy")
                self.assertEqual(
                    agy_calls,
                    [["plugin", "validate", str(plugin_dest), "--strict"]],
                )

                # Verify re-run cleans stale files and re-validates cleanly.
                stale_file = plugin_dest / "stale-leftover.txt"
                stale_file.write_text("stale", encoding="utf-8")
                rerun = subprocess.run(
                    ["bash", str(REPO_ROOT / "install-agy.sh")],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(rerun.returncode, 0, msg=rerun.stdout + rerun.stderr)
                self.assertFalse(stale_file.exists())
                self.assertEqual(len(fake_bin.calls("agy")), 2)

    def test_install_agy_sh_fails_when_agy_validate_rejects_bundle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dd-e2e-agy-fail-") as tmp_home_str:
            tmp_home = Path(tmp_home_str)
            with FakeBinDir({"agy": "echo 'validation failed' >&2\nexit 1"}) as fake_bin:
                env = fake_bin.env(_isolated_env(tmp_home))
                proc = subprocess.run(
                    ["bash", str(REPO_ROOT / "install-agy.sh")],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("validation failed", proc.stderr)


class TestAgyHookChainE2E(unittest.TestCase):
    """End-to-end tests of the installed Antigravity hook chain against TempGitRepo."""

    def test_installed_agy_hooks_enforce_readonly_live_key_and_evidence_gate(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="dd-e2e-hooks-home-") as tmp_home_str,
            TempGitRepo(files={"app.py": "VALUE = 1\n"}) as repo,
            FakeBinDir({"agy": "exit 0"}) as fake_bin,
        ):
            tmp_home = Path(tmp_home_str)
            env = fake_bin.env(_isolated_env(tmp_home))

            # Install the real Antigravity plugin bundle into temp HOME so hooks run
            # against the bundled shared modules, not just the repo source tree.
            install_proc = subprocess.run(
                ["bash", str(REPO_ROOT / "install-agy.sh")],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(install_proc.returncode, 0, msg=install_proc.stdout + install_proc.stderr)

            plugin_dir = tmp_home / ".gemini" / "config" / "plugins" / "development-department"
            hooks_dir = plugin_dir / "hooks"
            evidence_dir = tmp_home / "evidence"
            role_dir = tmp_home / "roles"
            hook_env = _isolated_env(
                tmp_home,
                {
                    "CLAUDE_TEAM_EVIDENCE_DIR": str(evidence_dir),
                    "AGY_ROLE_STATE_DIR": str(role_dir),
                },
            )

            # 1. agy_live_key_guard.py: deny live key, allow test key, fail open on bad JSON.
            synthetic_live_key = "sk_" + "live_" + "0123456789abcdef"
            synthetic_test_key = "sk_" + "test_" + "0123456789abcdef"
            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_live_key_guard.py",
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(repo.path / "app.py"), "Content": f"KEY={synthetic_live_key}"},
                    },
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "deny")

            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_live_key_guard.py",
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(repo.path / "app.py"), "Content": f"KEY={synthetic_test_key}"},
                    },
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "allow")

            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_live_key_guard.py",
                "not-valid-json",
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "allow")

            # 2. agy_readonly_guard.py: record subagent invocations, deny writes for security-reviewer,
            #    allow read-only commands for security-reviewer, allow writes for feature-builder.
            for role_name, prompt in (
                ("security-reviewer", "Audit auth module"),
                ("feature-builder", "Implement calculator"),
            ):
                proc, out = _run_agy_hook(
                    hooks_dir,
                    "agy_readonly_guard.py",
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "root-e2e",
                        "rootConversationId": "root-e2e",
                        "toolCall": {
                            "name": "invoke_subagent",
                            "args": {"TypeName": role_name, "Prompt": prompt},
                        },
                    },
                    env=hook_env,
                    cwd=plugin_dir,
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(out.get("decision"), "allow")

            sec_tx = tmp_home / "sec-transcript.jsonl"
            sec_tx.write_text(
                json.dumps({"type": "SYSTEM_MESSAGE", "content": "Audit auth module"}) + "\n",
                encoding="utf-8",
            )
            bld_tx = tmp_home / "bld-transcript.jsonl"
            bld_tx.write_text(
                json.dumps({"type": "SYSTEM_MESSAGE", "content": "Implement calculator"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "All tests passed!"}) + "\n",
                encoding="utf-8",
            )

            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_readonly_guard.py",
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "child-sec",
                    "rootConversationId": "root-e2e",
                    "transcriptPath": str(sec_tx),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf app.py"}},
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "deny")
            self.assertIn("security-reviewer", str(out.get("reason", "")))

            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_readonly_guard.py",
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "child-sec",
                    "rootConversationId": "root-e2e",
                    "transcriptPath": str(sec_tx),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "allow")

            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_readonly_guard.py",
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "child-bld",
                    "rootConversationId": "root-e2e",
                    "transcriptPath": str(bld_tx),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf build"}},
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "allow")

            # 3. agy_evidence_gate.py: reject prose-only stop, accept real evidence, reject stale evidence.
            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_evidence_gate.py",
                {
                    "hookEventName": "Stop",
                    "conversationId": "child-bld",
                    "rootConversationId": "root-e2e",
                    "transcriptPath": str(bld_tx),
                    "terminationReason": "NO_TOOL_CALL",
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "continue")

            # Produce real execution evidence via the bundled verification.py.
            ev_proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(hooks_dir / "verification.py"),
                    "run",
                    "--cwd",
                    str(repo.path),
                    "--kind",
                    "test",
                    "--",
                    sys.executable,
                    "-c",
                    "print('e2e-ok')",
                ],
                env=hook_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ev_proc.returncode, 0, msg=ev_proc.stdout + ev_proc.stderr)
            ev_match = EVIDENCE_RE.search(ev_proc.stdout)
            self.assertIsNotNone(ev_match, msg=ev_proc.stdout)
            ev_id = ev_match.group(1)

            with bld_tx.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": f"Implemented.\nEVIDENCE: {ev_id}\nWORKTREE: {repo.path}",
                        }
                    )
                    + "\n"
                )

            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_evidence_gate.py",
                {
                    "hookEventName": "Stop",
                    "conversationId": "child-bld",
                    "rootConversationId": "root-e2e",
                    "transcriptPath": str(bld_tx),
                    "terminationReason": "NO_TOOL_CALL",
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out, {})

            # Mutating the repo after verification makes the evidence stale -> rejected.
            repo.write("app.py", "VALUE = 2\n")
            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_evidence_gate.py",
                {
                    "hookEventName": "Stop",
                    "conversationId": "child-bld",
                    "rootConversationId": "root-e2e",
                    "transcriptPath": str(bld_tx),
                    "terminationReason": "NO_TOOL_CALL",
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out.get("decision"), "continue")
            self.assertIn("stale", str(out.get("reason", "")).lower())

            # Structured VERIFICATION BLOCKED (without EVIDENCE id) is allowed to return to lead.
            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_evidence_gate.py",
                {
                    "hookEventName": "Stop",
                    "conversationId": "child-bld",
                    "rootConversationId": "root-e2e",
                    "transcriptPath": str(bld_tx),
                    "lastAssistantMessage": "VERIFICATION BLOCKED: database fixture container unavailable",
                    "terminationReason": "NO_TOOL_CALL",
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out, {})

            # Non-coding subagent (security-reviewer) is not gated by evidence_gate.
            proc, out = _run_agy_hook(
                hooks_dir,
                "agy_evidence_gate.py",
                {
                    "hookEventName": "Stop",
                    "conversationId": "child-sec",
                    "rootConversationId": "root-e2e",
                    "transcriptPath": str(sec_tx),
                    "lastAssistantMessage": "No security findings.",
                    "terminationReason": "NO_TOOL_CALL",
                },
                env=hook_env,
                cwd=plugin_dir,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out, {})

    def test_langfuse_mock_ingestion_207_and_500_fail_open_contract(self) -> None:
        """Verify MockLangfuseServer 207 acceptance and 500 fail-open behavior without warnings.

        Note: `agy_langfuse_trace.py` is not present on this branch; this test validates the
        Langfuse ingestion endpoint contract (207 Multi-Status success and 500 fail-open).
        """
        def send_trace_fail_open(base_url: str, event_payload: dict[str, object]) -> tuple[bool, int | None]:
            req = urllib.request.Request(
                f"{base_url}/api/public/ingestion",
                data=json.dumps(event_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=2) as resp:
                    resp.read()
                    return True, resp.status
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                return False, code
            except urllib.error.URLError:
                return False, None

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with MockLangfuseServer(status_code=207) as server:
                ok_207, status_207 = send_trace_fail_open(
                    server.base_url,
                    {"batch": [{"id": "trace-1", "type": "trace-create"}]},
                )
                self.assertTrue(ok_207)
                self.assertEqual(status_207, 207)

                server.set_behavior(500)
                ok_500, status_500 = send_trace_fail_open(
                    server.base_url,
                    {"batch": [{"id": "trace-2", "type": "trace-create"}]},
                )
                self.assertFalse(ok_500)
                self.assertEqual(status_500, 500)

                self.assertEqual(len(server.requests), 2)
                self.assertEqual(server.requests[0]["path"], "/api/public/ingestion")
                self.assertEqual(server.requests[0]["json"]["batch"][0]["id"], "trace-1")
                self.assertEqual(server.requests[1]["json"]["batch"][0]["id"], "trace-2")

        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])


class TestVerificationCIGateE2E(unittest.TestCase):
    """End-to-end tests for `hooks/verification.py run` + `finalize --require-ci`."""

    VERIFICATION_SCRIPT = REPO_ROOT / "hooks" / "verification.py"

    def _run_verification(
        self,
        args: list[str],
        *,
        env: dict[str, str],
        cwd: Path,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(self.VERIFICATION_SCRIPT), *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_verification_run_and_finalize_require_ci_passes_on_green_head_checks(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="dd-e2e-verif-home-") as tmp_home_str,
            TempGitRepo(files={"calc.py": "def add(a, b):\n    return a + b\n"}) as repo,
        ):
            tmp_home = Path(tmp_home_str)
            repo.git("remote", "add", "origin", "https://github.com/acme/demo.git")
            head_sha = repo.head()

            gh_shim = _make_gh_shim(
                expected_repo="acme/demo",
                check_runs=[
                    {
                        "name": "unit-tests",
                        "status": "completed",
                        "conclusion": "success",
                        "html_url": f"https://github.com/acme/demo/runs/{head_sha[:8]}",
                    }
                ],
                statuses=[],
            )
            with FakeBinDir({"gh": gh_shim}) as fake_bin:
                env = fake_bin.env(
                    _isolated_env(
                        tmp_home,
                        {"CLAUDE_TEAM_EVIDENCE_DIR": str(tmp_home / "evidence")},
                    )
                )

                run_proc = self._run_verification(
                    [
                        "run",
                        "--cwd",
                        str(repo.path),
                        "--kind",
                        "test",
                        "--",
                        sys.executable,
                        "-B",
                        "-c",
                        "import calc; assert calc.add(2, 3) == 5",
                    ],
                    env=env,
                    cwd=repo.path,
                )
                self.assertEqual(run_proc.returncode, 0, msg=run_proc.stdout + run_proc.stderr)
                ev_match = EVIDENCE_RE.search(run_proc.stdout)
                self.assertIsNotNone(ev_match, msg=run_proc.stdout)
                ev_id = ev_match.group(1)

                fin_proc = self._run_verification(
                    [
                        "finalize",
                        "--cwd",
                        str(repo.path),
                        "--evidence",
                        ev_id,
                        "--require-ci",
                    ],
                    env=env,
                    cwd=repo.path,
                )
                self.assertEqual(fin_proc.returncode, 0, msg=fin_proc.stdout + fin_proc.stderr)
                fin_match = FINALIZED_RE.search(fin_proc.stdout)
                self.assertIsNotNone(fin_match, msg=fin_proc.stdout)
                fin_id = fin_match.group(1)

                # Verify gh was called for the exact HEAD commit SHA.
                gh_calls = fake_bin.calls("gh")
                self.assertEqual(
                    gh_calls,
                    [
                        ["api", f"repos/acme/demo/commits/{head_sha}/check-runs?per_page=100&page=1"],
                        ["api", f"repos/acme/demo/commits/{head_sha}/status?per_page=100&page=1"],
                    ],
                )

                # Inspect persisted finalization record via `verification.py show`.
                show_proc = self._run_verification(["show", fin_id], env=env, cwd=repo.path)
                self.assertEqual(show_proc.returncode, 0, msg=show_proc.stderr)
                record = json.loads(show_proc.stdout)
                self.assertEqual(record["record_type"], "final")
                self.assertTrue(record["ci_required"])
                self.assertEqual(record["head"], head_sha)
                self.assertEqual(record["ci"]["sha"], head_sha)
                self.assertEqual(record["ci"]["repository"], "acme/demo")
                self.assertEqual(record["evidence"], [ev_id])

    def test_finalize_require_ci_rejects_failing_missing_pending_and_dirty_states(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="dd-e2e-verif-fail-") as tmp_home_str,
            TempGitRepo(files={"mod.py": "X = 1\n"}) as repo,
        ):
            tmp_home = Path(tmp_home_str)
            repo.git("remote", "add", "origin", "https://github.com/acme/demo.git")
            base_env = _isolated_env(
                tmp_home,
                {"CLAUDE_TEAM_EVIDENCE_DIR": str(tmp_home / "evidence")},
            )

            run_proc = self._run_verification(
                [
                    "run",
                    "--cwd",
                    str(repo.path),
                    "--kind",
                    "test",
                    "--",
                    sys.executable,
                    "-c",
                    "print('ok')",
                ],
                env=base_env,
                cwd=repo.path,
            )
            self.assertEqual(run_proc.returncode, 0, msg=run_proc.stdout + run_proc.stderr)
            ev_match = EVIDENCE_RE.search(run_proc.stdout)
            self.assertIsNotNone(ev_match, msg=run_proc.stdout)
            ev_id = ev_match.group(1)

            cases = [
                (
                    "failing check run",
                    [{"name": "ci-tests", "status": "completed", "conclusion": "failure"}],
                    "did not pass",
                ),
                (
                    "missing checks",
                    [],
                    "no successful GitHub checks",
                ),
                (
                    "pending check run",
                    [{"name": "ci-tests", "status": "in_progress", "conclusion": None}],
                    "still pending",
                ),
            ]
            for label, runs, expected_err in cases:
                with self.subTest(case=label):
                    gh_shim = _make_gh_shim(expected_repo="acme/demo", check_runs=runs)
                    with FakeBinDir({"gh": gh_shim}) as fake_bin:
                        fin_proc = self._run_verification(
                            [
                                "finalize",
                                "--cwd",
                                str(repo.path),
                                "--evidence",
                                ev_id,
                                "--require-ci",
                            ],
                            env=fake_bin.env(base_env),
                            cwd=repo.path,
                        )
                        self.assertEqual(fin_proc.returncode, 2, msg=fin_proc.stdout + fin_proc.stderr)
                        self.assertIn(expected_err, fin_proc.stderr)

            # Dirty worktree must be rejected even if CI would have passed.
            repo.write("mod.py", "X = 2\n")
            green_shim = _make_gh_shim(
                expected_repo="acme/demo",
                check_runs=[{"name": "ci-tests", "status": "completed", "conclusion": "success"}],
            )
            with FakeBinDir({"gh": green_shim}) as fake_bin:
                dirty_proc = self._run_verification(
                    [
                        "finalize",
                        "--cwd",
                        str(repo.path),
                        "--evidence",
                        ev_id,
                        "--require-ci",
                    ],
                    env=fake_bin.env(base_env),
                    cwd=repo.path,
                )
                self.assertEqual(dirty_proc.returncode, 2, msg=dirty_proc.stdout + dirty_proc.stderr)
                self.assertIn("clean worktree", dirty_proc.stderr)
                self.assertEqual(fake_bin.calls("gh"), [])


if __name__ == "__main__":
    unittest.main()
