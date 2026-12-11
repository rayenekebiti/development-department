"""Unit tests for tools/lint_repo.py and pyproject.toml."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import lint_repo  # noqa: E402


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _make_executable(path: Path, content: str) -> Path:
    _write(path, content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestPythonSyntax(unittest.TestCase):
    def test_detects_syntax_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "tools" / "broken.py", "def bad(:\n    pass\n")
            issues = lint_repo.check_python_syntax(root)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].file, "tools/broken.py")
            self.assertEqual(issues[0].line, 1)
            self.assertEqual(issues[0].severity, "error")

    def test_valid_python_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "hooks" / "good.py", "def ok(x: int) -> int:\n    return x + 1\n")
            self.assertEqual(lint_repo.check_python_syntax(root), [])


class TestPythonAst(unittest.TestCase):
    def test_detects_bare_except(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "tools" / "bare.py",
                "try:\n    x = 1\nexcept:\n    x = 2\n",
            )
            issues = lint_repo.check_python_ast(root)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].file, "tools/bare.py")
            self.assertEqual(issues[0].line, 3)
            self.assertIn("except", issues[0].message.lower())

    def test_allows_typed_except(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "tools" / "typed.py",
                "try:\n    x = 1\nexcept ValueError:\n    x = 2\n",
            )
            self.assertEqual(lint_repo.check_python_ast(root), [])

    def test_detects_unclosed_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "tools" / "unclosed.py",
                "f = open('a.txt')\ndata = f.read()\n",
            )
            issues = lint_repo.check_python_ast(root)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].file, "tools/unclosed.py")
            self.assertEqual(issues[0].line, 1)
            self.assertIn("open", issues[0].message.lower())

    def test_detects_unclosed_open_inside_unrelated_with_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "tools" / "unclosed_body.py",
                "import contextlib\nwith contextlib.nullcontext():\n    f = open('a.txt')\n",
            )
            issues = lint_repo.check_python_ast(root)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].line, 3)

    def test_allows_with_open_and_exit_stack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "tools" / "managed.py",
                (
                    "import contextlib\n"
                    "def read_both(p1, p2):\n"
                    "    with open(p1, encoding='utf-8') as f1:\n"
                    "        a = f1.read()\n"
                    "    with contextlib.ExitStack() as stack:\n"
                    "        f2 = stack.enter_context(open(p2, encoding='utf-8'))\n"
                    "        b = f2.read()\n"
                    "    return a + b\n"
                ),
            )
            self.assertEqual(lint_repo.check_python_ast(root), [])


class TestShellSyntax(unittest.TestCase):
    def test_detects_bad_shell_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "bad.sh", "#!/usr/bin/env bash\nif [ 1 -eq 1 ]; then\n  echo hi\n")
            issues = lint_repo.check_shell_syntax(root)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].file, "bad.sh")
            self.assertEqual(issues[0].severity, "error")

    def test_valid_shell_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "sandbox" / "ok.sh", "#!/usr/bin/env bash\nset -euo pipefail\necho ok\n")
            self.assertEqual(lint_repo.check_shell_syntax(root), [])

    def test_passes_end_of_options_delimiter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sh_file = _write(root / "sandbox" / "ok.sh", "#!/usr/bin/env bash\necho ok\n")
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
            with mock.patch("lint_repo.shutil.which", return_value="/bin/bash"):
                with mock.patch("lint_repo.subprocess.run", return_value=fake_proc) as run_mock:
                    issues = lint_repo.check_shell_syntax(root)
            self.assertEqual(issues, [])
            run_mock.assert_called_once()
            cmd = run_mock.call_args.args[0]
            self.assertEqual(cmd, ["/bin/bash", "-n", "--", str(sh_file)])


class TestJsonFiles(unittest.TestCase):
    def test_detects_duplicate_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "settings" / "dup.json", '{"a": 1, "nested": {"k": 1, "k": 2}}\n')
            issues = lint_repo.check_json_files(root)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].file, "settings/dup.json")
            self.assertIn("duplicate", issues[0].message.lower())

    def test_detects_invalid_json_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "broken.json", '{"a": [1, 2,}\n')
            issues = lint_repo.check_json_files(root)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].file, "broken.json")
            self.assertEqual(issues[0].severity, "error")

    def test_detects_invalid_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad_utf8.json"
            bad.write_bytes(b'{"a": "\xff"}\n')
            issues = lint_repo.check_json_files(root)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].file, "bad_utf8.json")

    def test_valid_json_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "settings" / "ok.json", '{"a": 1, "b": {"c": true}}\n')
            self.assertEqual(lint_repo.check_json_files(root), [])


class TestExternalTools(unittest.TestCase):
    def test_missing_tools_non_strict_skips_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skipped: list[str] = []
            with mock.patch("lint_repo.shutil.which", return_value=None):
                issues = lint_repo.check_external_tools(root, strict=False, skipped_tools=skipped)
            self.assertEqual(issues, [])
            self.assertEqual(skipped, ["ruff", "shellcheck"])

    def test_missing_tools_strict_reports_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skipped: list[str] = []
            with mock.patch("lint_repo.shutil.which", return_value=None):
                issues = lint_repo.check_external_tools(root, strict=True, skipped_tools=skipped)
            self.assertEqual(len(issues), 2)
            self.assertEqual(skipped, ["ruff", "shellcheck"])
            messages = " ".join(i.message for i in issues)
            self.assertIn("ruff", messages)
            self.assertIn("shellcheck", messages)

    def test_runs_detected_ruff_and_reports_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            _write(root / "tools" / "x.py", "import os\n")
            _make_executable(
                fake_bin / "ruff",
                (
                    f"#!{sys.executable}\n"
                    "import json, sys\n"
                    "print(json.dumps([{\n"
                    "  'code': 'F401',\n"
                    "  'filename': 'tools/x.py',\n"
                    "  'location': {'row': 1, 'column': 8},\n"
                    "  'message': '`os` imported but unused',\n"
                    "}]))\n"
                    "sys.exit(1)\n"
                ),
            )
            _make_executable(
                fake_bin / "shellcheck",
                f"#!{sys.executable}\nimport sys\nprint('[]')\nsys.exit(0)\n",
            )
            with mock.patch.dict(os.environ, {"PATH": str(fake_bin)}):
                skipped: list[str] = []
                issues = lint_repo.check_external_tools(root, strict=True, skipped_tools=skipped)
            self.assertEqual(skipped, [])
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].code, "F401")
            self.assertEqual(issues[0].line, 1)

    def test_shellcheck_warning_is_non_blocking_and_error_fails_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            sh_file = _write(root / "sandbox" / "snapshot.sh", "#!/usr/bin/env bash\necho $x\n")
            _make_executable(
                fake_bin / "ruff",
                f"#!{sys.executable}\nimport sys\nprint('[]')\nsys.exit(0)\n",
            )
            _make_executable(
                fake_bin / "shellcheck",
                (
                    f"#!{sys.executable}\n"
                    "import json, sys\n"
                    "args = sys.argv[1:]\n"
                    "assert '--' in args, f'expected -- delimiter in {args}'\n"
                    "dash_idx = args.index('--')\n"
                    "assert args[dash_idx + 1:] == [str(" + repr(str(sh_file)) + ")], args\n"
                    "print(json.dumps([{\n"
                    "  'file': 'sandbox/snapshot.sh',\n"
                    "  'line': 2,\n"
                    "  'code': 2086,\n"
                    "  'level': 'warning',\n"
                    "  'message': 'Double quote to prevent globbing and word splitting.',\n"
                    "}]))\n"
                    "sys.exit(1)\n"
                ),
            )
            with mock.patch.dict(os.environ, {"PATH": f"{fake_bin}{os.pathsep}/bin{os.pathsep}/usr/bin"}):
                result = lint_repo.run_lint(root, strict_tools=True)
            self.assertTrue(result["ok"], msg=result)
            self.assertEqual(len(result["issues"]), 1)
            self.assertEqual(result["issues"][0]["code"], "SC2086")
            self.assertEqual(result["issues"][0]["severity"], "warning")

            _make_executable(
                fake_bin / "shellcheck",
                (
                    f"#!{sys.executable}\n"
                    "import json, sys\n"
                    "print(json.dumps([{\n"
                    "  'file': 'sandbox/snapshot.sh',\n"
                    "  'line': 2,\n"
                    "  'code': 1073,\n"
                    "  'level': 'error',\n"
                    "  'message': 'Couldn\\'t parse this.',\n"
                    "}]))\n"
                    "sys.exit(1)\n"
                ),
            )
            with mock.patch.dict(os.environ, {"PATH": f"{fake_bin}{os.pathsep}/bin{os.pathsep}/usr/bin"}):
                result_err = lint_repo.run_lint(root, strict_tools=True)
            self.assertFalse(result_err["ok"], msg=result_err)
            self.assertEqual(len(result_err["issues"]), 1)
            self.assertEqual(result_err["issues"][0]["code"], "SC1073")
            self.assertEqual(result_err["issues"][0]["severity"], "error")


class TestCliAndRepo(unittest.TestCase):
    def test_pyproject_toml_has_ruff_config(self) -> None:
        pyproject = ROOT / "pyproject.toml"
        self.assertTrue(pyproject.is_file(), "pyproject.toml must exist")
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        self.assertIn("ruff", data.get("tool", {}))
        self.assertIn("target-version", data["tool"]["ruff"])
        self.assertEqual(data["tool"]["ruff"]["lint"]["ignore"], ["E402", "E501"])
        self.assertNotIn("per-file-ignores", data["tool"]["ruff"]["lint"])

    def test_cli_passes_on_current_repo_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(TOOLS_DIR / "lint_repo.py"), "--json", "--root", str(ROOT)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual([i for i in payload["issues"] if i["severity"] != "warning"], [])
        self.assertIsInstance(payload["skipped_tools"], list)
        self.assertIsInstance(payload["duration_ms"], (int, float))

    def test_cli_exits_nonzero_on_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "tools" / "bad.py", "try:\n    pass\nexcept:\n    pass\n")
            proc = subprocess.run(
                [sys.executable, str(TOOLS_DIR / "lint_repo.py"), "--json", "--root", str(root)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertGreaterEqual(len(payload["issues"]), 1)

    def test_cli_strict_tools_fails_when_tools_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "tools" / "ok.py", "x = 1\n")
            env = dict(os.environ)
            # Keep bash accessible? Actually test with an empty PATH dir for ruff/shellcheck.
            empty_bin = Path(tmp) / "empty_bin"
            empty_bin.mkdir()
            bash_path = Path("/bin/bash")
            if bash_path.exists():
                (empty_bin / "bash").symlink_to(bash_path)
            env["PATH"] = str(empty_bin)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(TOOLS_DIR / "lint_repo.py"),
                    "--strict-tools",
                    "--json",
                    "--root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(sorted(payload["skipped_tools"]), ["ruff", "shellcheck"])


if __name__ == "__main__":
    unittest.main()
