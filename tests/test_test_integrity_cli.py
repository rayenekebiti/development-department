#!/usr/bin/env python3
"""Tests for tools/test_integrity.py standalone CLI and operator override tool."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CLI_PATH = os.path.join(REPO_ROOT, "tools", "test_integrity.py")
CORE_PATH = os.path.join(REPO_ROOT, "hooks", "test_integrity.py")

AGENT_ENV_MARKERS: tuple[str, ...] = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "ANTIGRAVITY_AGENT",
    "AGY_AGENT",
    "AGY_CONVERSATION_ID",
)


def _git(cwd: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", cwd, *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(path: str, files: dict[str, str] | None = None) -> str:
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", path], check=True, capture_output=True, text=True)
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    seed = files or {
        "app.py": "def add(a, b):\n    return a + b\n",
        "tests/test_app.py": (
            "import unittest\n"
            "from app import add\n\n"
            "class TestApp(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(1, 2), 3)\n"
        ),
        "tests/test_more.py": (
            "import unittest\n\n"
            "class TestMore(unittest.TestCase):\n"
            "    def test_truth(self):\n"
            "        self.assertEqual(2 * 2, 4)\n"
        ),
    }
    for rel, content in seed.items():
        full = os.path.join(path, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content)
    _git(path, "add", ".")
    _git(path, "commit", "-m", "init")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _clean_env(integrity_dir: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in AGENT_ENV_MARKERS}
    env["DD_TEST_INTEGRITY_DIR"] = integrity_dir
    if extra:
        env.update(extra)
    return env


def _run_cli(
    args: list[str],
    *,
    integrity_dir: str,
    script_path: str = CLI_PATH,
    extra_env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-I", script_path, *args],
        capture_output=True,
        text=True,
        env=_clean_env(integrity_dir, extra_env),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
    )


def _load_cli_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("tools_test_integrity_under_test", CLI_PATH)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Cannot load {CLI_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestIntegrityCli(unittest.TestCase):
    def test_cli_is_executable_and_has_shebang(self):
        self.assertTrue(os.path.isfile(CLI_PATH), f"Missing {CLI_PATH}")
        self.assertTrue(os.access(CLI_PATH, os.X_OK), f"{CLI_PATH} must be executable")
        with open(CLI_PATH, encoding="utf-8") as f:
            first_line = f.readline().strip()
        self.assertEqual(first_line, "#!/usr/bin/env python3")

    def test_check_clean_weakened_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            idir = os.path.join(tmp, "integrity")
            base_sha = _init_repo(repo)

            # 1. Clean repo -> exit 0
            res = _run_cli(["check", "--project", repo, "--json"], integrity_dir=idir)
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["base_sha"], base_sha)
            self.assertEqual(payload["blocking_findings"], [])

            # 2. Introduce test weakening -> exit 1 with file:line and JSON findings
            test_file = os.path.join(repo, "tests", "test_app.py")
            with open(test_file, "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n\n"
                    "class TestApp(unittest.TestCase):\n"
                    "    @unittest.skip('later')\n"
                    "    def test_add(self):\n"
                    "        self.assertTrue(True)\n"
                )
            res_text = _run_cli(["check", "--project", repo], integrity_dir=idir)
            self.assertEqual(res_text.returncode, 1, res_text.stderr)
            self.assertIn("tests/test_app.py:", res_text.stdout)

            res_json = _run_cli(["check", "--project", repo, "--json"], integrity_dir=idir)
            self.assertEqual(res_json.returncode, 1, res_json.stderr)
            bad = json.loads(res_json.stdout)
            self.assertFalse(bad["ok"])
            self.assertGreaterEqual(len(bad["blocking_findings"]), 1)

            # 3. Missing directory / non-git repo / invalid base -> exit 2
            missing = _run_cli(["check", "--project", os.path.join(tmp, "nope")], integrity_dir=idir)
            self.assertEqual(missing.returncode, 2)

            nongit = os.path.join(tmp, "nongit")
            os.makedirs(nongit)
            res_nongit = _run_cli(["check", "--project", nongit, "--json"], integrity_dir=idir)
            self.assertEqual(res_nongit.returncode, 2)
            self.assertIsNotNone(json.loads(res_nongit.stdout)["error"])

            bad_base = _run_cli(["check", "--project", repo, "--base", "deadbeef999999"], integrity_dir=idir)
            self.assertEqual(bad_base.returncode, 2)

            # 4. Corrupt override file -> exit 2 (fail-closed)
            ov_dir = os.path.join(idir, "overrides")
            os.makedirs(ov_dir, exist_ok=True)
            with open(os.path.join(ov_dir, "corrupt.json"), "w", encoding="utf-8") as f:
                f.write("{corrupt json")
            res_corrupt = _run_cli(["check", "--project", repo], integrity_dir=idir)
            self.assertEqual(res_corrupt.returncode, 2)

    def test_inspect_command_subcommand(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            idir = os.path.join(tmp, "integrity")
            _init_repo(repo)

            # Allowed unfiltered command -> exit 0
            ok_res = _run_cli(
                ["inspect-command", "--project", repo, "--json", "--", "python3", "-m", "unittest"],
                integrity_dir=idir,
            )
            self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
            ok_data = json.loads(ok_res.stdout)
            self.assertTrue(ok_data["ok"])
            self.assertFalse(ok_data["scoped"])

            # Allowed but scoped single-file command -> exit 0, scoped=True
            scoped_res = _run_cli(
                ["inspect-command", "--project", repo, "--json", "--", "python3", "-m", "unittest", "tests/test_app.py"],
                integrity_dir=idir,
            )
            self.assertEqual(scoped_res.returncode, 0, scoped_res.stderr)
            self.assertTrue(json.loads(scoped_res.stdout)["scoped"])

            # Rejected commands -> exit 1
            bad_commands = [
                ["true"],
                ["sh", "-c", "pytest"],
                ["pytest", "-k", "test_add"],
                ["pytest", "||", "true"],
                ["rm", "-f", "tests/test_app.py"],
            ]
            for cmd in bad_commands:
                with self.subTest(cmd=cmd):
                    res = _run_cli(
                        ["inspect-command", "--project", repo, "--json", "--", *cmd],
                        integrity_dir=idir,
                    )
                    self.assertEqual(res.returncode, 1, res.stderr)
                    data = json.loads(res.stdout)
                    self.assertFalse(data["ok"])
                    self.assertTrue(data["reason"])

            # Error cases: missing command or missing project -> exit 2
            no_cmd = _run_cli(["inspect-command", "--project", repo, "--"], integrity_dir=idir)
            self.assertEqual(no_cmd.returncode, 2)
            no_proj = _run_cli(
                ["inspect-command", "--project", os.path.join(tmp, "missing"), "--", "pytest"],
                integrity_dir=idir,
            )
            self.assertEqual(no_proj.returncode, 2)

    def test_grant_override_rejects_non_tty_and_agent_env_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            idir = os.path.join(tmp, "integrity")
            _init_repo(repo)

            # 1. Non-TTY subprocess -> exit 2, no override written
            non_tty = _run_cli(
                [
                    "grant-override",
                    "--project",
                    repo,
                    "--files",
                    "tests/test_app.py",
                    "--reason",
                    "spec update",
                ],
                integrity_dir=idir,
            )
            self.assertEqual(non_tty.returncode, 2)
            self.assertIn("TTY", non_tty.stderr)
            self.assertFalse(os.path.exists(os.path.join(idir, "overrides")))

            # 2. TTY mocked as True, but agent env markers present -> exit 2
            cli = _load_cli_module()
            for marker in AGENT_ENV_MARKERS:
                with self.subTest(marker=marker):
                    fake_stdin = mock.MagicMock()
                    fake_stdin.isatty.return_value = True
                    stderr_buf = io.StringIO()
                    env_patch = _clean_env(idir, {marker: "1"})
                    with (
                        mock.patch.dict(os.environ, env_patch, clear=True),
                        mock.patch.object(sys, "stdin", fake_stdin),
                        contextlib.redirect_stderr(stderr_buf),
                    ):
                        rc = cli.main(
                            [
                                "grant-override",
                                "--project",
                                repo,
                                "--files",
                                "tests/test_app.py",
                                "--reason",
                                "spec update",
                            ]
                        )
                    self.assertEqual(rc, 2)
                    self.assertIn(marker, stderr_buf.getvalue())
                    self.assertFalse(os.path.exists(os.path.join(idir, "overrides")))

    def test_grant_override_tty_status_check_and_revoke_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            idir = os.path.join(tmp, "integrity")
            base_sha = _init_repo(repo)

            # Weaken tests/test_app.py
            with open(os.path.join(repo, "tests", "test_app.py"), "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n\n"
                    "class TestApp(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertTrue(True)\n"
                )
            self.assertEqual(_run_cli(["check", "--project", repo], integrity_dir=idir).returncode, 1)

            # Grant override using a real PTY stdin in a subprocess (clean env, no agent markers)
            master_fd, slave_fd = pty.openpty()
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-I",
                        CLI_PATH,
                        "grant-override",
                        "--project",
                        repo,
                        "--files",
                        "tests/test_app.py,tests/test_more.py",
                        "--reason",
                        "Intentional spec change",
                        "--base",
                        base_sha,
                        "--plan",
                        "docs/plans/spec.md",
                        "--ttl-hours",
                        "12",
                    ],
                    stdin=slave_fd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=_clean_env(idir),
                )
            finally:
                os.close(slave_fd)
                os.close(master_fd)

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Override granted:", proc.stdout)

            # Check passes while override is active
            chk_ok = _run_cli(["check", "--project", repo, "--json"], integrity_dir=idir)
            self.assertEqual(chk_ok.returncode, 0, chk_ok.stderr)
            chk_data = json.loads(chk_ok.stdout)
            self.assertTrue(chk_data["ok"])
            self.assertEqual(len(chk_data["active_overrides"]), 1)
            self.assertGreaterEqual(len(chk_data["overridden_findings"]), 1)
            override_id = chk_data["active_overrides"][0]["id"]

            # Status reports active overrides, resolved base, project root, and summary
            st_json = _run_cli(["status", "--project", repo, "--json"], integrity_dir=idir)
            self.assertEqual(st_json.returncode, 0, st_json.stderr)
            st_data = json.loads(st_json.stdout)
            self.assertEqual(st_data["base_sha"], base_sha)
            self.assertEqual(os.path.realpath(st_data["root"]), os.path.realpath(repo))
            self.assertEqual(len(st_data["active_overrides"]), 1)
            self.assertTrue(st_data["summary"]["clean"])

            st_text = _run_cli(["status", "--project", repo], integrity_dir=idir)
            self.assertEqual(st_text.returncode, 0, st_text.stderr)
            self.assertIn(base_sha, st_text.stdout)
            self.assertIn(override_id, st_text.stdout)

            # Revoke by ID -> check fails again
            rev_one = _run_cli(["revoke-override", "--project", repo, "--id", override_id], integrity_dir=idir)
            self.assertEqual(rev_one.returncode, 0, rev_one.stderr)
            self.assertIn("1", rev_one.stdout)
            self.assertEqual(_run_cli(["check", "--project", repo], integrity_dir=idir).returncode, 1)

            # Grant another override via main() with mocked TTY, then revoke --all
            cli = _load_cli_module()
            fake_stdin = mock.MagicMock()
            fake_stdin.isatty.return_value = True
            with (
                mock.patch.dict(os.environ, _clean_env(idir), clear=True),
                mock.patch.object(sys, "stdin", fake_stdin),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = cli.main(
                    [
                        "grant-override",
                        "--project",
                        repo,
                        "--files",
                        "tests/test_app.py",
                        "--reason",
                        "Second override",
                    ]
                )
            self.assertEqual(rc, 0)
            rev_all = _run_cli(["revoke-override", "--project", repo, "--all"], integrity_dir=idir)
            self.assertEqual(rev_all.returncode, 0, rev_all.stderr)
            self.assertEqual(_run_cli(["check", "--project", repo], integrity_dir=idir).returncode, 1)

            # Invalid revoke-override ID -> exit 2
            rev_bad = _run_cli(["revoke-override", "--project", repo, "--id", "not-hex"], integrity_dir=idir)
            self.assertEqual(rev_bad.returncode, 2)

    def test_committed_base_diff_invalid_grant_args_and_status_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            idir = os.path.join(tmp, "integrity")
            base_sha = _init_repo(repo)

            # Commit a weakened test in repo
            with open(os.path.join(repo, "tests", "test_app.py"), "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n\n"
                    "class TestApp(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        pass\n"
                )
            _git(repo, "add", "tests/test_app.py")
            _git(repo, "commit", "-m", "weaken test")

            # Clean against HEAD, fails against base_sha
            self.assertEqual(_run_cli(["check", "--project", repo], integrity_dir=idir).returncode, 0)
            res_base = _run_cli(["check", "--project", repo, "--base", base_sha, "--json"], integrity_dir=idir)
            self.assertEqual(res_base.returncode, 1)
            self.assertFalse(json.loads(res_base.stdout)["ok"])

            # Invalid grant-override args on TTY -> exit 2
            cli = _load_cli_module()
            fake_stdin = mock.MagicMock()
            fake_stdin.isatty.return_value = True
            for bad_args in (
                ["--files", "tests/test_app.py", "--reason", "   "],
                ["--files", "tests/test_app.py", "--reason", "ok", "--ttl-hours", "0"],
                ["--files", "../outside.py", "--reason", "ok"],
            ):
                with (
                    mock.patch.dict(os.environ, _clean_env(idir), clear=True),
                    mock.patch.object(sys, "stdin", fake_stdin),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    rc = cli.main(["grant-override", "--project", repo, *bad_args])
                self.assertEqual(rc, 2)

            # Status on non-git dir and corrupt override -> exit 2
            nongit = os.path.join(tmp, "nongit")
            os.makedirs(nongit)
            self.assertEqual(_run_cli(["status", "--project", nongit], integrity_dir=idir).returncode, 2)

            os.makedirs(os.path.join(idir, "overrides"), exist_ok=True)
            with open(os.path.join(idir, "overrides", "bad.json"), "w", encoding="utf-8") as f:
                f.write("{")
            self.assertEqual(_run_cli(["status", "--project", repo, "--json"], integrity_dir=idir).returncode, 2)

    def test_installed_layouts_import_core_in_isolated_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            idir = os.path.join(tmp, "integrity")
            _init_repo(repo)

            # 1. Antigravity layout: ~/.gemini/config/plugins/development-department/{tools,hooks}
            agy_base = os.path.join(tmp, "home", ".gemini", "config", "plugins", "development-department")
            os.makedirs(os.path.join(agy_base, "tools"), exist_ok=True)
            os.makedirs(os.path.join(agy_base, "hooks"), exist_ok=True)
            agy_cli = os.path.join(agy_base, "tools", "test_integrity.py")
            shutil.copy2(CLI_PATH, agy_cli)
            shutil.copy2(CORE_PATH, os.path.join(agy_base, "hooks", "test_integrity.py"))

            r_agy = _run_cli(
                ["status", "--project", repo, "--json"],
                integrity_dir=idir,
                script_path=agy_cli,
                extra_env={"HOME": os.path.join(tmp, "home")},
            )
            self.assertEqual(r_agy.returncode, 0, r_agy.stderr)
            self.assertTrue(json.loads(r_agy.stdout)["summary"]["clean"])

            # 2. Real install.sh Claude Code layout: ~/.claude/tools/development-department/test_integrity.py + ~/.claude/hooks/team/test_integrity.py
            claude_home = os.path.join(tmp, "home-claude")
            claude_tools = os.path.join(claude_home, ".claude", "tools", "development-department")
            claude_hooks = os.path.join(claude_home, ".claude", "hooks", "team")
            os.makedirs(claude_tools, exist_ok=True)
            os.makedirs(claude_hooks, exist_ok=True)
            claude_cli = os.path.join(claude_tools, "test_integrity.py")
            shutil.copy2(CLI_PATH, claude_cli)
            shutil.copy2(CORE_PATH, os.path.join(claude_hooks, "test_integrity.py"))

            r_claude = _run_cli(
                ["status", "--project", repo, "--json"],
                integrity_dir=idir,
                script_path=claude_cli,
                extra_env={"HOME": claude_home},
            )
            self.assertEqual(r_claude.returncode, 0, r_claude.stderr)
            self.assertTrue(json.loads(r_claude.stdout)["summary"]["clean"])

            # 3. Also verify ~/.claude/hooks/team lookup via HOME even when CLI is invoked via a symlink elsewhere
            symlink_cli = os.path.join(tmp, "dd-test-integrity")
            os.symlink(claude_cli, symlink_cli)
            r_sym = _run_cli(
                ["status", "--project", repo, "--json"],
                integrity_dir=idir,
                script_path=symlink_cli,
                extra_env={"HOME": claude_home},
            )
            self.assertEqual(r_sym.returncode, 0, r_sym.stderr)
            self.assertTrue(json.loads(r_sym.stdout)["summary"]["clean"])


if __name__ == "__main__":
    unittest.main()
