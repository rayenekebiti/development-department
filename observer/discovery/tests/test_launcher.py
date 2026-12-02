import json
from pathlib import Path
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
