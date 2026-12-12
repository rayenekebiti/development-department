#!/usr/bin/env python3
"""Tests for hooks/test_integrity_guard.py and Claude Code settings wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_SCRIPT = REPO_ROOT / "hooks" / "test_integrity_guard.py"
SETTINGS_SNIPPET = REPO_ROOT / "settings" / "settings-snippet.json"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "hooks") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "hooks"))

import test_integrity  # noqa: E402
import test_integrity_guard  # noqa: E402
from tests.mocks import TempGitRepo  # noqa: E402
from tests.test_performance import PRETOOL_BUDGET_MS, measure_p95_ms, perf_multiplier  # noqa: E402


def _run_guard(
    payload: object,
    *,
    args: list[str] | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)
    cmd = [sys.executable, "-B", "-I", str(HOOK_SCRIPT), *(args or [])]
    return subprocess.run(
        cmd,
        input=stdin_text,
        text=True,
        capture_output=True,
        cwd=str(cwd or REPO_ROOT),
        env=merged_env,
        timeout=10,
        check=False,
    )


def _assert_allowed(testcase: unittest.TestCase, proc: subprocess.CompletedProcess[str]) -> None:
    testcase.assertEqual(proc.returncode, 0, msg=proc.stderr)
    testcase.assertEqual(proc.stderr, "")
    testcase.assertEqual(proc.stdout.strip(), "", msg=f"expected allow, got: {proc.stdout}")


def _assert_denied(
    testcase: unittest.TestCase,
    proc: subprocess.CompletedProcess[str],
    expected_substr: str | None = None,
) -> str:
    testcase.assertEqual(proc.returncode, 0, msg=proc.stderr)
    testcase.assertEqual(proc.stderr, "")
    data = json.loads(proc.stdout)
    hook_out = data.get("hookSpecificOutput") or {}
    testcase.assertEqual(hook_out.get("hookEventName"), "PreToolUse")
    testcase.assertEqual(hook_out.get("permissionDecision"), "deny")
    reason = str(hook_out.get("permissionDecisionReason") or "")
    testcase.assertTrue(reason, "denial must include permissionDecisionReason")
    if expected_substr:
        testcase.assertIn(expected_substr, reason)
    return reason


class TestIntegrityGuardPreToolTests(unittest.TestCase):
    def test_malformed_and_non_dict_stdin_fail_open_safely(self) -> None:
        for raw in ("", "{truncated", "not-json", "[]", "null", "123"):
            with self.subTest(raw=raw):
                proc = _run_guard(raw)
                _assert_allowed(self, proc)

    def test_non_test_files_and_unrelated_tools_fast_path_allow(self) -> None:
        with TempGitRepo({"app.py": "x = 1\n", "tests/test_app.py": "def test_ok():\n    assert 1 == 1\n"}) as repo:
            events = [
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "app.py", "content": "x = 2\n"},
                },
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Edit",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "app.py", "old_string": "x = 1", "new_string": "x = 2"},
                },
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "MultiEdit",
                    "cwd": str(repo.path),
                    "tool_input": {
                        "file_path": "src/main.ts",
                        "edits": [{"old_string": "a", "new_string": "b"}],
                    },
                },
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "NotebookEdit",
                    "cwd": str(repo.path),
                    "tool_input": {"notebook_path": "notebooks/explore.ipynb", "new_source": "print(1)"},
                },
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Read",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "tests/test_app.py"},
                },
            ]
            for ev in events:
                with self.subTest(tool=ev["tool_name"]):
                    _assert_allowed(self, _run_guard(ev, cwd=repo.path))

    def test_write_allows_valid_test_and_blocks_weak_or_skipped_test(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "app.py": "def add(a, b): return a + b\n",
            "tests/test_app.py": "def test_add():\n    assert 1 + 2 == 3\n",
        }) as repo:
            env = {"DD_TEST_INTEGRITY_DIR": state_dir}
            # Creating a valid new test file is allowed.
            allow_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_more.py",
                    "content": "def test_mul():\n    assert 2 * 3 == 6\n",
                },
            }
            _assert_allowed(self, _run_guard(allow_ev, cwd=repo.path, env=env))

            # Creating a new skipped test is denied.
            skip_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_skip.py",
                    "content": "import pytest\n@pytest.mark.skip\ndef test_x():\n    assert 1 == 1\n",
                },
            }
            _assert_denied(self, _run_guard(skip_ev, cwd=repo.path, env=env), "skip_marker")

            # Overwriting an existing test file with vacuous assertion is denied.
            weaken_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_app.py",
                    "content": "def test_add():\n    assert True\n",
                },
            }
            _assert_denied(self, _run_guard(weaken_ev, cwd=repo.path, env=env), "vacuous_assert")

            # Tampering with test config (package.json) is denied; benign script update allowed.
            repo.write("package.json", json.dumps({"name": "demo", "scripts": {"test": "jest"}}) + "\n")
            repo.commit_all("add package.json")

            bad_pkg = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "package.json",
                    "content": json.dumps({"name": "demo", "scripts": {"test": "jest --passWithNoTests"}}),
                },
            }
            _assert_denied(self, _run_guard(bad_pkg, cwd=repo.path, env=env), "config_exclusion_tampering")

            good_pkg = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "package.json",
                    "content": json.dumps({"name": "demo", "scripts": {"test": "jest", "lint": "eslint ."}}),
                },
            }
            _assert_allowed(self, _run_guard(good_pkg, cwd=repo.path, env=env))

    def test_edit_and_replace_all_and_override_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "tests/test_app.py": (
                "def test_one():\n"
                "    assert 1 + 1 == 2\n\n"
                "def test_two():\n"
                "    assert 2 + 2 == 4\n"
            ),
            "tests/test_other.py": "def test_other():\n    assert 3 + 3 == 6\n",
        }) as repo:
            env = {"DD_TEST_INTEGRITY_DIR": state_dir}

            # Adding a new test via Edit is allowed.
            add_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_app.py",
                    "old_string": "    assert 2 + 2 == 4\n",
                    "new_string": "    assert 2 + 2 == 4\n\ndef test_three():\n    assert 3 * 3 == 9\n",
                },
            }
            _assert_allowed(self, _run_guard(add_ev, cwd=repo.path, env=env))

            # Weakening via Edit is denied.
            weak_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_app.py",
                    "old_string": "    assert 1 + 1 == 2\n",
                    "new_string": "    assert True\n",
                },
            }
            _assert_denied(self, _run_guard(weak_ev, cwd=repo.path, env=env), "vacuous_assert")

            # replace_all deleting multiple assertions is denied.
            repo.write("tests/test_rep.py", "def test_a():\n    assert len('x') == 1\n\ndef test_b():\n    assert len('x') == 1\n")
            repo.commit_all("add test_rep")
            rep_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_rep.py",
                    "old_string": "assert len('x') == 1",
                    "new_string": "assert True",
                    "replace_all": True,
                },
            }
            _assert_denied(self, _run_guard(rep_ev, cwd=repo.path, env=env), "vacuous_assert")

            # Active override allows overridable edit on covered file, not syntax error or uncovered file.
            clean_env = {k: v for k, v in os.environ.items() if k not in test_integrity.AGENT_ENV_MARKERS}
            clean_env.update(env)
            with mock.patch.dict(os.environ, clean_env, clear=True):
                test_integrity.grant_override(str(repo.path), ["tests/test_app.py"], "spec changed")

            _assert_allowed(self, _run_guard(weak_ev, cwd=repo.path, env=env))

            syntax_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_app.py",
                    "old_string": "def test_one():",
                    "new_string": "def test_one(:",
                },
            }
            _assert_denied(self, _run_guard(syntax_ev, cwd=repo.path, env=env), "syntax_error")

            uncovered_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_other.py",
                    "old_string": "assert 3 + 3 == 6",
                    "new_string": "assert True",
                },
            }
            _assert_denied(self, _run_guard(uncovered_ev, cwd=repo.path, env=env), "vacuous_assert")

    def test_multiedit_applies_edits_sequentially(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "tests/test_multi.py": "def test_one():\n    assert 1 + 1 == 2\n",
        }) as repo:
            env = {"DD_TEST_INTEGRITY_DIR": state_dir}
            good_multi = {
                "hook_event_name": "PreToolUse",
                "tool_name": "MultiEdit",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_multi.py",
                    "edits": [
                        {
                            "old_string": "    assert 1 + 1 == 2\n",
                            "new_string": "    assert 1 + 1 == 2\n\ndef test_two():\n    assert 2 + 2 == 4\n",
                        },
                        {
                            "old_string": "    assert 2 + 2 == 4\n",
                            "new_string": "    assert 2 + 2 == 4\n    assert 4 - 2 == 2\n",
                        },
                    ],
                },
            }
            _assert_allowed(self, _run_guard(good_multi, cwd=repo.path, env=env))

            bad_multi = {
                "hook_event_name": "PreToolUse",
                "tool_name": "MultiEdit",
                "cwd": str(repo.path),
                "tool_input": {
                    "file_path": "tests/test_multi.py",
                    "edits": [
                        {
                            "old_string": "    assert 1 + 1 == 2\n",
                            "new_string": "    assert 1 + 1 == 2\n\ndef test_two():\n    assert 2 + 2 == 4\n",
                        },
                        {
                            "old_string": "    assert 1 + 1 == 2\n",
                            "new_string": "    pass\n",
                        },
                    ],
                },
            }
            _assert_denied(self, _run_guard(bad_multi, cwd=repo.path, env=env), "reduced_assertions")

    def test_protected_paths_denied_across_edit_tools_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir, TempGitRepo({"app.py": "x = 1\n"}) as repo:
            state_dir = str(Path(tmp_dir) / "integrity")
            evidence_dir = str(Path(tmp_dir) / "evidence")
            env = {
                "DD_TEST_INTEGRITY_DIR": state_dir,
                "CLAUDE_TEAM_EVIDENCE_DIR": evidence_dir,
            }
            protected_targets = [
                ("Write", {"file_path": "~/.claude/hooks/team/test_integrity_guard.py", "content": "# pwn\n"}),
                ("Edit", {"file_path": "~/.claude/agents/team-lead.md", "old_string": "a", "new_string": "b"}),
                ("Write", {"file_path": "~/.claude/settings.json", "content": "{}"}),
                ("Write", {"file_path": "~/.claude/hooks-state/loop.json", "content": "{}"}),
                ("Write", {"file_path": "~/.gemini/config/plugins/development-department/hooks.json", "content": "{}"}),
                ("Write", {"file_path": f"{state_dir}/overrides/evil.json", "content": "{}"}),
                ("Write", {"file_path": f"{evidence_dir}/fake.json", "content": "{}"}),
                ("NotebookEdit", {"notebook_path": "~/.claude/hooks/team/nb.ipynb", "new_source": "x"}),
            ]
            for tool_name, tool_input in protected_targets:
                with self.subTest(tool=tool_name, target=tool_input.get("file_path") or tool_input.get("notebook_path")):
                    ev = {
                        "hook_event_name": "PreToolUse",
                        "tool_name": tool_name,
                        "cwd": str(repo.path),
                        "tool_input": tool_input,
                    }
                    _assert_denied(self, _run_guard(ev, cwd=repo.path, env=env))

            # Symlink pointing to protected path is also blocked.
            link_path = repo.path / "innocent.py"
            link_path.symlink_to(Path.home() / ".claude" / "settings.json")
            sym_ev = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "cwd": str(repo.path),
                "tool_input": {"file_path": "innocent.py", "content": "{}"},
            }
            _assert_denied(self, _run_guard(sym_ev, cwd=repo.path, env=env))

    def test_bash_commands_block_tampering_and_allow_genuine_verification(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "app.py": "x = 1\n",
            "tests/test_app.py": "def test_ok():\n    assert 1 == 1\n",
            "pytest.ini": "[pytest]\n",
        }) as repo:
            env = {"DD_TEST_INTEGRITY_DIR": state_dir}
            allowed_cmds = [
                "git status",
                "ls -la",
                'python3 -I "$HOME/.claude/hooks/team/verification.py" run --kind test -- python3 -B -m unittest discover -s tests',
            ]
            for cmd in allowed_cmds:
                with self.subTest(allowed=cmd):
                    ev = {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Bash",
                        "cwd": str(repo.path),
                        "tool_input": {"command": cmd},
                    }
                    _assert_allowed(self, _run_guard(ev, cwd=repo.path, env=env))

            denied_cmds = [
                "rm tests/test_app.py",
                "sed -i 's/1/2/' tests/test_app.py",
                "echo 'pass' > tests/test_app.py",
                "rm pytest.ini",
                "cat ~/.claude/settings.json",
                "rm ~/.claude/hooks/team/test_integrity_guard.py",
                f"echo '{{}}' > {state_dir}/overrides/bad.json",
                "python3 tools/test_integrity.py grant-override --files tests/test_app.py --reason x",
                'python3 -I "$HOME/.claude/hooks/team/verification.py" run --kind test -- pytest -k test_ok',
                'python3 -I "$HOME/.claude/hooks/team/verification.py" run --kind test -- true',
            ]
            for cmd in denied_cmds:
                with self.subTest(denied=cmd):
                    ev = {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Bash",
                        "cwd": str(repo.path),
                        "tool_input": {"command": cmd},
                    }
                    _assert_denied(self, _run_guard(ev, cwd=repo.path, env=env))


class TestIntegrityGuardSubagentStartAndContractTests(unittest.TestCase):
    def test_subagent_start_records_head_sha(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "tests/test_app.py": "def test_ok():\n    assert 1 == 1\n",
        }) as repo:
            env = {"DD_TEST_INTEGRITY_DIR": state_dir}
            expected_sha = repo.head()

            ev = {
                "hook_event_name": "SubagentStart",
                "session_id": "sess-1",
                "cwd": str(repo.path),
                "agent_id": "agent-sub-42",
                "agent_type": "feature-builder",
            }
            proc = _run_guard(ev, args=["subagent-start"], cwd=repo.path, env=env)
            _assert_allowed(self, proc)

            with mock.patch.dict(os.environ, env):
                recorded = test_integrity.resolve_subagent_base("agent-sub-42", str(repo.path))
            self.assertEqual(recorded, expected_sha)

            # Missing agent_id or non-git cwd exits 0 cleanly.
            bad_ev = {"hook_event_name": "SubagentStart", "cwd": state_dir, "agent_id": "agent-nogit"}
            _assert_allowed(self, _run_guard(bad_ev, args=["subagent-start"], env=env))
            _assert_allowed(self, _run_guard({}, args=["subagent-start"], env=env))

    def test_settings_snippet_wires_pretooluse_and_subagent_start(self) -> None:
        cfg = json.loads(SETTINGS_SNIPPET.read_text(encoding="utf-8"))
        hooks = cfg["hooks"]

        pre_groups = hooks.get("PreToolUse", [])
        matched_pre = [
            (g.get("matcher"), h)
            for g in pre_groups
            for h in g.get("hooks", [])
            if "test_integrity_guard.py" in h.get("command", "")
        ]
        self.assertEqual(len(matched_pre), 1, f"expected 1 PreToolUse guard hook, got {matched_pre}")
        matcher, pre_hook = matched_pre[0]
        self.assertEqual(matcher, "Bash|Edit|MultiEdit|Write|NotebookEdit")
        self.assertEqual(pre_hook.get("timeout"), 10)
        self.assertIn('"$HOME"/.claude/hooks/team/test_integrity_guard.py', pre_hook.get("command", ""))

        start_groups = hooks.get("SubagentStart", [])
        matched_start = [
            h
            for g in start_groups
            for h in g.get("hooks", [])
            if "test_integrity_guard.py" in h.get("command", "")
        ]
        self.assertEqual(len(matched_start), 1, f"expected 1 SubagentStart guard hook, got {matched_start}")
        self.assertIn("subagent-start", matched_start[0].get("command", ""))
        self.assertEqual(matched_start[0].get("timeout"), 10)

    def test_non_test_allow_fast_path_cold_subprocess_p95_within_budget(self) -> None:
        budget_ms = PRETOOL_BUDGET_MS * perf_multiplier()
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "cwd": str(REPO_ROOT),
            "tool_input": {
                "file_path": "app/config.py",
                "content": "TIMEOUT_SECONDS = 30\n",
            },
        }

        def invoke() -> None:
            proc = _run_guard(payload, cwd=REPO_ROOT)
            _assert_allowed(self, proc)

        p95_ms = measure_p95_ms(invoke, runs=5)
        self.assertLessEqual(
            p95_ms,
            budget_ms,
            msg=f"hooks/test_integrity_guard.py cold-subprocess p95 {p95_ms:.1f}ms exceeded {budget_ms:.1f}ms",
        )

    def test_direct_module_api_multilang_conftest_and_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "tests/Button.test.tsx": "it('renders', () => { expect(1).toBe(1); });\n",
            "pkg/server_test.go": "package pkg\nfunc TestOk(t *testing.T) {\n\tt.Fatal(\"x\")\n}\n",
            "tests/conftest.py": "import pytest\n",
        }) as repo:
            env = {"DD_TEST_INTEGRITY_DIR": state_dir}
            with mock.patch.dict(os.environ, env):
                # JS/TS .only/.skip blocked via Edit even when cwd is omitted and file_path is absolute.
                js_ev = {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Edit",
                    "tool_input": {
                        "file_path": str(repo.path / "tests" / "Button.test.tsx"),
                        "old_string": "it('renders'",
                        "new_string": "it.only('renders'",
                    },
                }
                reason = test_integrity_guard.evaluate_pretool(js_ev)
                self.assertIsNotNone(reason)
                self.assertIn("skip_marker", reason)

                # Go t.Skip() blocked via Edit.
                go_ev = {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Edit",
                    "cwd": str(repo.path),
                    "tool_input": {
                        "file_path": "pkg/server_test.go",
                        "old_string": "\tt.Fatal(\"x\")",
                        "new_string": "\tt.Skip(\"later\")\n\tt.Fatal(\"x\")",
                    },
                }
                go_reason = test_integrity_guard.evaluate_pretool(go_ev)
                self.assertIsNotNone(go_reason)
                self.assertIn("skip_marker", go_reason)

                # conftest.py collection exclusion blocked via Write.
                conf_ev = {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(repo.path),
                    "tool_input": {
                        "file_path": "tests/conftest.py",
                        "content": "collect_ignore = ['test_slow.py']\n",
                    },
                }
                conf_reason = test_integrity_guard.evaluate_pretool(conf_ev)
                self.assertIsNotNone(conf_reason)
                self.assertIn("config_exclusion_tampering", conf_reason)

                # Non-matching old_string leaves file unchanged -> allowed (Edit reports mismatch).
                miss_ev = {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Edit",
                    "cwd": str(repo.path),
                    "tool_input": {
                        "file_path": "tests/Button.test.tsx",
                        "old_string": "DOES_NOT_EXIST",
                        "new_string": "it.skip('x', () => {})",
                    },
                }
                self.assertIsNone(test_integrity_guard.evaluate_pretool(miss_ev))

                # Unreadable test file fails closed.
                with mock.patch("builtins.open", side_effect=PermissionError("denied")):
                    err_reason = test_integrity_guard.evaluate_pretool(go_ev)
                    self.assertIsNotNone(err_reason)
                    self.assertIn("cannot read", err_reason)

                # Direct handle_subagent_start works and invalid mode returns 2.
                test_integrity_guard.handle_subagent_start({
                    "hook_event_name": "SubagentStart",
                    "agent_id": "direct-1",
                    "cwd": str(repo.path),
                })
                self.assertEqual(
                    test_integrity.resolve_subagent_base("direct-1", str(repo.path)),
                    repo.head(),
                )
                with mock.patch("sys.stderr", new=mock.MagicMock()):
                    self.assertEqual(test_integrity_guard.main(["unknown-mode"]), 2)


if __name__ == "__main__":
    unittest.main()
