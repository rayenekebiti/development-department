import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import launcher


class LauncherDiagnosticTest(unittest.TestCase):
    def test_fixed_startup_error_categories(self):
        cases = {
            "invalid_arguments": "Error: unknown option '--bad'",
            "agent_not_found": "Error: agent 'team-lead' not found",
            "authentication_required": "Invalid API key. Please run /login",
            "oauth_refresh_error": "OAuth refresh token failed",
            "settings_error": "Failed to read settings: invalid JSON",
            "mcp_config_error": "MCP config invalid",
            "network_error": "fetch failed",
            "unclassified_startup_error": "SENSITIVE RAW ERROR 9f31",
        }
        for expected, text in cases.items():
            with self.subTest(expected=expected):
                category = launcher.classify_startup_error(text)
                self.assertEqual(category, expected)
                self.assertNotIn("SENSITIVE", category)

    def test_trace_events_missing_valid_and_malformed(self):
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "events.jsonl"
            self.assertEqual(launcher.trace_events(trace), [])
            trace.write_text(
                json.dumps({"hook_event_name": "SessionStart"}) + "\n"
                + json.dumps({"hook_event_name": "UserPromptSubmit"}) + "\n"
            )
            self.assertEqual(launcher.trace_events(trace), ["SessionStart", "UserPromptSubmit"])
            trace.write_text("not json\n")
            self.assertEqual(launcher.trace_events(trace), [])

    def test_terminal_states_are_fixed_categories(self):
        cases = {
            "": "no_output",
            "Do you trust the files in this folder?": "workspace_trust",
            "Choose the text style you prefer": "onboarding_theme",
            "Please run /login": "login_required",
            "Select your model": "model_selection",
            "? for shortcuts": "interactive_ready",
            "Do you want to run this command?": "permission_prompt",
            "Error: failed": "error_displayed",
            "something else": "unclassified_output",
        }
        for text, expected in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(launcher.classify_terminal_state(text), expected)

    def test_ansi_is_removed_without_retaining_content(self):
        self.assertEqual(launcher.clean(b"\x1b[31mSTATUS: VERIFIED\x1b[0m\r\n"), "STATUS: VERIFIED\n\n")


class LauncherPermissionTest(unittest.TestCase):
    HOME = Path("/tmp/observer-run/home")

    def bash_rules(self):
        tools = launcher.allowed_tools(self.HOME).split(",")
        return [tool[len("Bash("):-1] for tool in tools if tool.startswith("Bash(")]

    def test_no_interpreter_or_find_wildcards(self):
        rules = self.bash_rules()
        for forbidden in ("python3:*", "python3 *", "find:*", "find *", "cd:*", "echo:*", "git worktree:*"):
            self.assertNotIn(forbidden, rules)
        for rule in rules:
            with self.subTest(rule=rule):
                self.assertFalse(rule.startswith(("find", "cd", "echo", "cat", "bash", "sh ", "env")), rule)

    def test_no_unscoped_file_write_tools(self):
        tools = launcher.allowed_tools(self.HOME).split(",")
        for tool in ("Edit", "Write", "MultiEdit"):
            self.assertNotIn(tool, tools)

    def test_python_rules_are_exact_except_the_finalize_prefix(self):
        python = [rule for rule in self.bash_rules() if rule.startswith("python3")]
        self.assertIn(launcher.TEST_COMMAND, python)
        prefixes = [rule for rule in python if rule.endswith("*")]
        self.assertEqual(prefixes, [f"python3 -I {self.HOME}/.claude/hooks/team/verification.py finalize:*"])
        for rule in python:
            if rule not in prefixes:
                self.assertNotIn("*", rule)
                self.assertTrue(rule.endswith(launcher.TEST_COMMANDS), rule)

    def test_real_home_is_denied_to_file_tools(self):
        self.assertEqual(launcher.denied_tools(Path("/home/operator")),
                         "Read(//home/operator/**),Edit(//home/operator/**)")


class LauncherSandboxTest(unittest.TestCase):
    def test_sandbox_is_enabled_and_fails_closed(self):
        sandbox = launcher.sandbox_settings(Path("/home/x"), Path("/tmp/state"))
        self.assertIs(sandbox["enabled"], True)
        self.assertIs(sandbox["failIfUnavailable"], True)
        self.assertIs(sandbox["allowUnsandboxedCommands"], False)
        self.assertIs(sandbox["autoAllowBashIfSandboxed"], False)
        self.assertNotIn("enableWeakerNestedSandbox", sandbox)

    def test_sandbox_hides_the_real_home_and_runtime_dir_and_limits_writes(self):
        sandbox = launcher.sandbox_settings(Path("/home/x"), Path("/tmp/state"))
        self.assertEqual(sandbox["filesystem"]["denyRead"], ["/home/x", str(launcher.runtime_dir())])
        self.assertEqual(sandbox["filesystem"]["allowWrite"], ["/tmp/state"])
        self.assertNotIn("allowedDomains", sandbox.get("network", {}))

    def test_observer_settings_install_the_bash_guard(self):
        groups = launcher.observer_settings()["hooks"]["PreToolUse"]
        guards = [group for group in groups if "command_guard.py" in json.dumps(group)]
        self.assertEqual(len(guards), 1)
        self.assertEqual(guards[0]["matcher"], "Bash")

    def test_every_git_rule_is_covered_by_the_option_guard(self):
        # prefix rules accept options, so the guard must be in place for each of them
        import command_guard
        for flag in ("--output=/x", "-c", "--ext-diff", "--no-index"):
            self.assertTrue(command_guard.reason(f"git diff {flag}", ""), flag)


class LauncherHomeIsolationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_throwaway_home_holds_only_the_repository_hooks(self):
        home = launcher.prepare_home(self.root / "home")
        files = sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_file())
        expected = sorted(f".claude/hooks/team/{p.name}" for p in (launcher.ROOT / "hooks").glob("*.py"))
        self.assertEqual(files, expected)
        self.assertEqual(home.stat().st_mode & 0o777, 0o700)
        self.assertFalse((home / ".claude" / ".credentials.json").exists())

    def test_launch_env_home_is_not_the_real_one(self):
        real = launcher.real_home()
        home = self.root / "home"
        source = {"HOME": str(real), "PATH": "/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "token",
                  "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "host", "SSH_AUTH_SOCK": "/run/agent",
                  "GH_TOKEN": "gh", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/bus",
                  "XDG_CONFIG_HOME": str(real / ".config"), "LC_ALL": "C.UTF-8"}
        env = launcher.launch_env(source, home, {"TEAM_LOOP_STATE_DIR": "/tmp/state"})
        self.assertEqual(env["HOME"], str(home))
        self.assertNotEqual(Path(env["HOME"]).resolve(), real)
        self.assertFalse(launcher.within(env["HOME"], real))
        for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
            self.assertTrue(launcher.within(env[key], home), key)
        for key in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "SSH_AUTH_SOCK", "GH_TOKEN",
                    "DBUS_SESSION_BUS_ADDRESS"):
            self.assertNotIn(key, env)
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "token")
        self.assertEqual(env["LC_ALL"], "C.UTF-8")
        self.assertEqual(env["TEAM_LOOP_STATE_DIR"], "/tmp/state")
        self.assertNotIn(str(real), [value for key, value in env.items() if key != "PATH"])

    def run_main(self, **variables):
        run_dir = self.root / "run"
        base = {key: value for key, value in os.environ.items() if key not in launcher.AUTH_VARIABLES}
        base.update(CLAUDE_DISCOVERY_RUN_DIR=str(run_dir), **variables)
        with mock.patch.dict(os.environ, base, clear=True), \
                mock.patch.object(launcher, "invoke") as invoke, \
                mock.patch.object(launcher, "prepare_fixture") as prepare, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = launcher.main()
        invoke.assert_not_called()
        prepare.assert_not_called()
        return code, json.loads((run_dir / "run.json").read_text())

    def test_main_stops_without_a_token(self):
        code, status = self.run_main()
        self.assertEqual((code, status["outcome"]), (1, "auth_token_required"))

    def test_main_refuses_a_fixture_inside_the_real_home(self):
        code, status = self.run_main(CLAUDE_CODE_OAUTH_TOKEN="test-token",
                                     CLAUDE_DISCOVERY_FIXTURE_PARENT=str(launcher.real_home()))
        self.assertEqual((code, status["outcome"]), (1, "fixture_parent_inside_home"))
        self.assertNotIn("test-token", json.dumps(status))

    def test_main_launches_the_cli_in_the_throwaway_home(self):
        run_dir, fixtures = self.root / "run", self.root / "fixtures"
        base = {key: value for key, value in os.environ.items() if key not in launcher.AUTH_VARIABLES}
        base.update(CLAUDE_DISCOVERY_RUN_DIR=str(run_dir), CLAUDE_DISCOVERY_FIXTURE_PARENT=str(fixtures),
                    CLAUDE_CODE_OAUTH_TOKEN="test-token", SSH_AUTH_SOCK="/run/agent")
        calls = []

        def fake_invoke(argv, cwd, env, timeout):
            calls.append((argv, cwd, env))
            return {"exit_code": 0, "timed_out": False,
                    "stream": {"result": {"final_status": "VERIFIED"}}}

        with mock.patch.dict(os.environ, base, clear=True), \
                mock.patch.object(launcher, "invoke", side_effect=fake_invoke), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(launcher.main(), 0)
        (argv, cwd, env), = calls
        real = launcher.real_home()
        home = Path(env["HOME"])
        self.assertFalse(launcher.within(home, real))
        self.assertTrue(launcher.within(home, fixtures))
        self.assertTrue((home / ".claude" / "hooks" / "team" / "verification.py").is_file())
        self.assertFalse(launcher.within(cwd, real))
        self.assertNotIn("SSH_AUTH_SOCK", env)
        allowed = argv[argv.index("--allowedTools") + 1]
        self.assertEqual(allowed, launcher.allowed_tools(home))
        self.assertNotIn("Bash(python3:*)", allowed)
        self.assertNotIn("Bash(find:*)", allowed)
        self.assertEqual(argv[argv.index("--disallowedTools") + 1], launcher.denied_tools(real))
        status = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(status["outcome"], "workflow_returned")
        self.assertNotIn("test-token", json.dumps(status))
        settings = json.loads((run_dir / "observer-settings.json").read_text())
        state = Path(status["fixture"]["hook_state_path"])
        self.assertEqual(settings["sandbox"], launcher.sandbox_settings(real, state))
        self.assertEqual(argv[argv.index("--settings") + 1], str(run_dir / "observer-settings.json"))
        tmp = Path(env["CLAUDE_CODE_TMPDIR"])
        self.assertEqual(env["TMPDIR"], str(tmp))
        self.assertTrue(launcher.within(tmp, fixtures))
        self.assertEqual(env["OBSERVER_FIXTURE_ROOT"], str(cwd))
        self.assertEqual(status["configuration"]["bash_sandbox"]["failIfUnavailable"], True)
        self.assertIn("not a filesystem boundary", status["environment"]["home_isolation"])
        exclude = (cwd / ".git" / "info" / "exclude").read_text().split()
        self.assertIn(".bashrc", exclude)

    def test_within(self):
        self.assertTrue(launcher.within(self.root / "a" / "b", self.root))
        self.assertTrue(launcher.within(self.root, self.root))
        self.assertFalse(launcher.within(self.root.parent, self.root))


if __name__ == "__main__":
    unittest.main()
