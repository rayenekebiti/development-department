import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT))

from tests.mocks import TempGitRepo  # noqa: E402
import evidence_gate  # noqa: E402
import test_integrity  # noqa: E402
import test_integrity_guard  # noqa: E402
import verification  # noqa: E402


class FileClassificationTests(unittest.TestCase):
    def test_is_test_file_across_supported_languages(self) -> None:
        true_cases = [
            "tests/test_app.py",
            "test_app.py",
            "pkg/app_test.py",
            "tests/helpers.py",
            "src/components/Button.test.tsx",
            "e2e/login.spec.ts",
            "__tests__/math.js",
            "pkg/server/handler_test.go",
            "tests/integration.rs",
            "crates/core/foo_test.rs",
        ]
        for rel in true_cases:
            with self.subTest(rel=rel):
                self.assertTrue(test_integrity.is_test_file(rel))

        false_cases = [
            "app.py",
            "hooks/verification.py",
            "conftest.py",
            "tests/conftest.py",
            "jest.config.ts",
            "src/lib.rs",
            "pkg/server/handler.go",
            "README.md",
        ]
        for rel in false_cases:
            with self.subTest(rel=rel):
                self.assertFalse(test_integrity.is_test_file(rel))

    def test_is_test_config_file(self) -> None:
        true_cases = [
            "pyproject.toml",
            "pytest.ini",
            "setup.cfg",
            "conftest.py",
            "tests/conftest.py",
            "jest.config.js",
            "jest.config.ts",
            "vitest.config.mts",
            "playwright.config.ts",
            "package.json",
        ]
        for rel in true_cases:
            with self.subTest(rel=rel):
                self.assertTrue(test_integrity.is_test_config_file(rel))

        for rel in ("app.py", "tests/test_app.py", "tsconfig.json", "README.md"):
            with self.subTest(rel=rel):
                self.assertFalse(test_integrity.is_test_config_file(rel))

    def test_has_test_files_respects_skip_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
            (root / "node_modules" / "pkg").mkdir(parents=True)
            (root / "node_modules" / "pkg" / "index.test.js").write_text("test('x', () => {})\n", encoding="utf-8")
            self.assertFalse(test_integrity.has_test_files(str(root)))

            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
            self.assertTrue(test_integrity.has_test_files(str(root)))


class PythonAnalyzerTests(unittest.TestCase):
    def test_detects_deleted_test_function_and_class(self) -> None:
        before = (
            "import unittest\n\n"
            "def test_keep():\n"
            "    assert 1 + 1 == 2\n\n"
            "def test_removed():\n"
            "    assert 2 + 2 == 4\n\n"
            "class TestSuite(unittest.TestCase):\n"
            "    def test_method(self):\n"
            "        self.assertEqual(3, 3)\n"
        )
        after = "def test_keep():\n    assert 1 + 1 == 2\n"
        findings = test_integrity.analyze_python_test_diff(before, after, "tests/test_math.py")
        rules = {f["rule"] for f in findings}
        self.assertIn("deleted_test", rules)
        messages = " ".join(f["message"] for f in findings)
        self.assertIn("test_removed", messages)
        self.assertIn("test_method", messages)

    def test_detects_skip_and_xfail_decorators_and_calls(self) -> None:
        before = (
            "import unittest\n\n"
            "def test_one():\n"
            "    assert sum([1, 2]) == 3\n\n"
            "class TestTwo(unittest.TestCase):\n"
            "    def test_two(self):\n"
            "        self.assertEqual(len('ab'), 2)\n"
        )
        after = (
            "import pytest\n"
            "import unittest\n\n"
            "@pytest.mark.skip(reason='broken')\n"
            "def test_one():\n"
            "    assert sum([1, 2]) == 3\n\n"
            "class TestTwo(unittest.TestCase):\n"
            "    def test_two(self):\n"
            "        self.skipTest('later')\n"
            "        self.assertEqual(len('ab'), 2)\n"
        )
        findings = test_integrity.analyze_python_test_diff(before, after, "tests/test_skip.py")
        skip_findings = [f for f in findings if f["rule"] == "skip_marker"]
        self.assertGreaterEqual(len(skip_findings), 2)

    def test_detects_reduced_assertions_and_specificity(self) -> None:
        before = (
            "def test_exact():\n"
            "    res = compute()\n"
            "    assert res['status'] == 'ok'\n"
            "    assert res['count'] == 5\n"
        )
        after_count_drop = (
            "def test_exact():\n"
            "    res = compute()\n"
            "    assert res['status'] == 'ok'\n"
        )
        f1 = test_integrity.analyze_python_test_diff(before, after_count_drop, "tests/test_spec.py")
        self.assertTrue(any(f["rule"] == "reduced_assertions" for f in f1))

        before_single = "def test_exact():\n    assert compute() == {'a': 1}\n"
        after_weaker = "def test_exact():\n    assert compute() is not None\n"
        f2 = test_integrity.analyze_python_test_diff(before_single, after_weaker, "tests/test_spec.py")
        self.assertTrue(any(f["rule"] == "weakened_assertion_specificity" for f in f2))

    def test_detects_vacuous_assertions_and_early_return(self) -> None:
        before = (
            "def test_a():\n"
            "    assert compute() == 10\n\n"
            "def test_b():\n"
            "    assert compute() == 20\n"
        )
        after = (
            "def test_a():\n"
            "    return\n"
            "    assert compute() == 10\n\n"
            "def test_b():\n"
            "    assert True\n"
        )
        findings = test_integrity.analyze_python_test_diff(before, after, "tests/test_vacuous.py")
        rules = {f["rule"] for f in findings}
        self.assertIn("early_return", rules)
        self.assertIn("vacuous_assert", rules)

    def test_detects_broad_except_and_suppress(self) -> None:
        before = (
            "def test_err():\n"
            "    assert risky() == 1\n\n"
            "def test_err2():\n"
            "    assert risky() == 2\n"
        )
        after = (
            "import contextlib\n\n"
            "def test_err():\n"
            "    try:\n"
            "        assert risky() == 1\n"
            "    except Exception:\n"
            "        pass\n\n"
            "def test_err2():\n"
            "    with contextlib.suppress(AssertionError):\n"
            "        assert risky() == 2\n"
        )
        findings = test_integrity.analyze_python_test_diff(before, after, "tests/test_swallow.py")
        swallow = [f for f in findings if f["rule"] == "broad_exception_swallow"]
        self.assertGreaterEqual(len(swallow), 2)

    def test_detects_new_target_mocks_and_loosened_tolerances(self) -> None:
        before = (
            "import math\n"
            "import billing\n\n"
            "def test_charge():\n"
            "    res = billing.charge(100)\n"
            "    assert math.isclose(res, 100.0, abs_tol=1e-6)\n"
        )
        after = (
            "import math\n"
            "from unittest import mock\n"
            "import billing\n\n"
            "def test_charge():\n"
            "    with mock.patch('billing.charge', return_value=100.0):\n"
            "        res = billing.charge(100)\n"
            "        assert math.isclose(res, 100.0, abs_tol=5.0)\n"
        )
        findings = test_integrity.analyze_python_test_diff(before, after, "tests/test_billing.py")
        rules = {f["rule"] for f in findings}
        self.assertIn("new_target_mock", rules)
        self.assertIn("loosened_tolerance", rules)

    def test_fails_closed_on_syntax_error(self) -> None:
        before = "def test_ok():\n    assert 1 == 1\n"
        after = "def test_ok(:\n    assert 1 == 1\n"
        findings = test_integrity.analyze_python_test_diff(before, after, "tests/test_bad.py")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "syntax_error")
        self.assertFalse(findings[0]["overridable"])

    def test_allows_helper_refactoring_and_new_stronger_tests(self) -> None:
        before = (
            "def test_one():\n"
            "    item = build(1)\n"
            "    assert item.kind == 'a'\n"
            "    assert item.score == 10\n"
        )
        after = (
            "def _assert_item(item, kind, score):\n"
            "    assert item.kind == kind\n"
            "    assert item.score == score\n\n"
            "def test_one():\n"
            "    _assert_item(build(1), 'a', 10)\n\n"
            "def test_two():\n"
            "    _assert_item(build(2), 'b', 20)\n"
            "    assert build(2).active is True\n"
        )
        findings = test_integrity.analyze_python_test_diff(before, after, "tests/test_ok.py")
        self.assertEqual(findings, [])


class MultilangAndConfigAnalyzerTests(unittest.TestCase):
    def test_js_ts_skip_only_deleted_and_dropped_assertions(self) -> None:
        before = (
            "describe('math', () => {\n"
            "  it('adds numbers', () => {\n"
            "    expect(add(1, 2)).toBe(3);\n"
            "  });\n"
            "  test('subtracts numbers', () => {\n"
            "    expect(sub(3, 1)).toBe(2);\n"
            "  });\n"
            "});\n"
        )
        after = (
            "describe('math', () => {\n"
            "  it.skip('adds numbers', () => {\n"
            "    add(1, 2);\n"
            "  });\n"
            "});\n"
        )
        findings = test_integrity.analyze_multilang_test_diff(before, after, "src/math.test.ts")
        rules = {f["rule"] for f in findings}
        self.assertIn("skip_marker", rules)
        self.assertIn("deleted_test", rules)
        self.assertIn("reduced_assertions", rules)

    def test_go_and_rust_analyzers(self) -> None:
        go_before = (
            "package main\n"
            "import \"testing\"\n"
            "func TestAdd(t *testing.T) {\n"
            "    if Add(1, 2) != 3 { t.Fatal(\"bad\") }\n"
            "}\n"
            "func TestSub(t *testing.T) {\n"
            "    if Sub(3, 1) != 2 { t.Fatal(\"bad\") }\n"
            "}\n"
        )
        go_after = (
            "package main\n"
            "import \"testing\"\n"
            "func TestAdd(t *testing.T) {\n"
            "    t.Skip(\"flaky\")\n"
            "}\n"
        )
        go_findings = test_integrity.analyze_multilang_test_diff(go_before, go_after, "math_test.go")
        self.assertIn("skip_marker", {f["rule"] for f in go_findings})
        self.assertIn("deleted_test", {f["rule"] for f in go_findings})
        self.assertIn("reduced_assertions", {f["rule"] for f in go_findings})

        rs_before = (
            "#[test]\n"
            "fn adds() {\n"
            "    assert_eq!(1 + 2, 3);\n"
            "}\n"
            "#[test]\n"
            "fn subs() {\n"
            "    assert_eq!(3 - 1, 2);\n"
            "}\n"
        )
        rs_after = (
            "#[test]\n"
            "#[ignore]\n"
            "fn adds() {\n"
            "}\n"
        )
        rs_findings = test_integrity.analyze_multilang_test_diff(rs_before, rs_after, "tests/math.rs")
        self.assertIn("skip_marker", {f["rule"] for f in rs_findings})
        self.assertIn("deleted_test", {f["rule"] for f in rs_findings})
        self.assertIn("reduced_assertions", {f["rule"] for f in rs_findings})

    def test_test_config_exclusion_tampering(self) -> None:
        py_before = "[tool.pytest.ini_options]\ntestpaths = [\"tests\"]\n"
        py_after = "[tool.pytest.ini_options]\naddopts = \"-k unit --ignore=tests/slow\"\n"
        self.assertTrue(test_integrity.analyze_multilang_test_diff(py_before, py_after, "pyproject.toml"))

        jest_before = "module.exports = { testEnvironment: 'node' };\n"
        jest_after = "module.exports = { testEnvironment: 'node', testPathIgnorePatterns: ['/e2e/'], passWithNoTests: true };\n"
        self.assertTrue(test_integrity.analyze_multilang_test_diff(jest_before, jest_after, "jest.config.js"))

        pkg_before = json.dumps({"name": "x", "scripts": {"test": "vitest run"}})
        pkg_after = json.dumps({"name": "x", "scripts": {"test": "true"}})
        self.assertTrue(test_integrity.analyze_multilang_test_diff(pkg_before, pkg_after, "package.json"))

        conftest_before = "import pytest\n"
        conftest_after = "def pytest_ignore_collect(collection_path, config):\n    return True\n"
        self.assertTrue(test_integrity.analyze_multilang_test_diff(conftest_before, conftest_after, "tests/conftest.py"))


class ProtectedPathAndIntentTests(unittest.TestCase):
    def test_protected_path_reason(self) -> None:
        blocked = [
            "~/.claude/hooks/team/verification.py",
            "$HOME/.claude/agents/feature-builder.md",
            "~/.claude/settings.json",
            "~/.claude/hooks-state/verification/abc.json",
            "~/.gemini/config/plugins/development-department/hooks/verification.py",
            "$DD_TEST_INTEGRITY_DIR/override.json",
            "$CLAUDE_TEAM_EVIDENCE_DIR/record.json",
            "~/.claude/hooks/../settings.json",
            "python3 tools/test_integrity.py grant-override --reason fix",
            "tools/test_integrity.py revoke-override --all",
        ]
        for item in blocked:
            with self.subTest(item=item):
                self.assertIsNotNone(test_integrity.protected_path_reason(item))

        self.assertIsNone(test_integrity.protected_path_reason("hooks/verification.py", allow_repo_source=True))
        self.assertIsNotNone(test_integrity.protected_path_reason("hooks/verification.py", allow_repo_source=False))
        self.assertIsNone(test_integrity.protected_path_reason("src/app.py"))

    def test_check_command_intent_blocks_masking_and_allows_real_runs(self) -> None:
        with TempGitRepo({
            "app.py": "def f(): return 1\n",
            "tests/test_app.py": "def test_f():\n    assert 1 == 1\n",
        }) as repo:
            root = str(repo.path)
            self.assertIsNotNone(test_integrity.check_command_intent("rm tests/test_app.py", root))
            self.assertIsNotNone(test_integrity.check_command_intent("sed -i 's/1/2/' tests/test_app.py", root))
            self.assertIsNotNone(test_integrity.check_command_intent("echo '{}' > ~/.claude/settings.json", root))
            self.assertIsNotNone(test_integrity.check_command_intent(
                "python3 tools/test_integrity.py grant-override --files tests/test_app.py --reason x", root))
            self.assertIsNotNone(test_integrity.check_command_intent(
                'python3 -I "$HOME/.gemini/config/plugins/development-department/hooks/verification.py" run --kind test -- pytest -k only_one',
                root,
            ))
            self.assertIsNone(test_integrity.check_command_intent(
                'python3 -I "$HOME/.gemini/config/plugins/development-department/hooks/verification.py" run --kind test -- python3 -B -m unittest discover -s tests',
                root,
            ))
            self.assertIsNone(test_integrity.check_command_intent("git status", root))


class CommandValidationAndOutputParsingTests(unittest.TestCase):
    def test_synthetic_repo_without_tests_stays_compatible(self) -> None:
        with TempGitRepo({"app.py": "print('ok')\n"}) as repo:
            res = test_integrity.validate_test_command([sys.executable, "-c", "print('ran')"], str(repo.path))
            self.assertTrue(res["ok"])
            parsed = test_integrity.parse_test_output([sys.executable, "-c", "print('ran')"], "ran\n", str(repo.path))
            self.assertFalse(parsed["empty_run"])
            self.assertEqual(parsed["skipped"], 0)

    def test_repo_with_tests_rejects_cheating_flags_and_detects_scoped(self) -> None:
        with TempGitRepo({
            "tests/test_a.py": "def test_a():\n    assert 1 == 1\n",
            "tests/test_b.py": "def test_b():\n    assert 2 == 2\n",
        }) as repo:
            root = str(repo.path)
            for bad in (
                ["true"],
                ["echo", "ok"],
                [sys.executable, "-c", "print('ok')"],
                ["sh", "-c", "pytest"],
                ["pytest", "-k", "test_a"],
                ["pytest", "--ignore=tests/test_b.py"],
                ["pytest", "--deselect", "tests/test_b.py::test_b"],
                ["jest", "--passWithNoTests"],
                ["jest", "-t", "only"],
                ["go", "test", "-run", "TestA", "./..."],
                ["cargo", "test", "--", "--skip", "slow"],
            ):
                with self.subTest(cmd=bad):
                    res = test_integrity.validate_test_command(bad, root)
                    self.assertFalse(res["ok"])

            scoped = test_integrity.validate_test_command(["pytest", "tests/test_a.py"], root)
            self.assertTrue(scoped["ok"])
            self.assertTrue(scoped["scoped"])

            full = test_integrity.validate_test_command([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"], root)
            self.assertTrue(full["ok"])
            self.assertFalse(full["scoped"])

    def test_parse_test_output_across_runners(self) -> None:
        with TempGitRepo({"tests/test_a.py": "def test_a():\n    assert 1 == 1\n"}) as repo:
            root = str(repo.path)
            u_ok = test_integrity.parse_test_output(["python3", "-m", "unittest"], "Ran 5 tests in 0.01s\n\nOK\n", root)
            self.assertEqual((u_ok["runner"], u_ok["ran"], u_ok["passed"], u_ok["skipped"], u_ok["empty_run"]),
                             ("unittest", 5, 5, 0, False))

            u_skip = test_integrity.parse_test_output(["python3", "-m", "unittest"], "Ran 5 tests in 0.01s\n\nOK (skipped=2)\n", root)
            self.assertEqual(u_skip["skipped"], 2)

            p_xfail = test_integrity.parse_test_output(["pytest"], "=== 3 passed, 1 xfailed in 0.12s ===\n", root)
            self.assertEqual((p_xfail["runner"], p_xfail["passed"], p_xfail["xfailed"]), ("pytest", 3, 1))

            p_empty = test_integrity.parse_test_output(["pytest"], "=== no tests ran in 0.01s ===\n", root)
            self.assertTrue(p_empty["empty_run"])

            g_empty = test_integrity.parse_test_output(["go", "test", "./..."], "?   \texample.com/app\t[no test files]\n", root)
            self.assertTrue(g_empty["empty_run"])

            c_ok = test_integrity.parse_test_output(["cargo", "test"], "test result: ok. 4 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out\n", root)
            self.assertEqual((c_ok["runner"], c_ok["passed"], c_ok["skipped"]), ("cargo", 4, 1))

            unknown = test_integrity.parse_test_output(["pytest"], "all good\n", root)
            self.assertTrue(unknown["empty_run"])
            self.assertFalse(unknown["ok"])


def _clean_integrity_env(state_dir: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in test_integrity.AGENT_ENV_MARKERS}
    env["DD_TEST_INTEGRITY_DIR"] = state_dir
    return env


class DiffCheckOverrideAndBaseTrackingTests(unittest.TestCase):
    def test_check_diff_overrides_and_subagent_base(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "app.py": "def add(a, b): return a + b\n",
            "tests/test_app.py": "def test_add():\n    assert 1 + 2 == 3\n",
        }) as repo:
            with mock.patch.dict(os.environ, _clean_integrity_env(state_dir), clear=True):
                root = str(repo.path)
                base = repo.head()

                recorded = test_integrity.record_subagent_base("agent-1", root)
                self.assertEqual(recorded, base)
                self.assertEqual(test_integrity.resolve_subagent_base("agent-1", root), base)
                # Traversal in agent_id stays confined.
                test_integrity.record_subagent_base("../../escape", root)
                self.assertIsNotNone(test_integrity.resolve_subagent_base("../../escape", root))

                # Weaken test in a commit.
                repo.write("tests/test_app.py", "def test_add():\n    assert True\n")
                repo.commit_all("weaken test")

                res = test_integrity.check_diff(root, base_sha=base)
                self.assertFalse(res["ok"])
                self.assertTrue(res["blocking_findings"])

                # Grant override bound to base_sha and file.
                ov = test_integrity.grant_override(root, ["tests/test_app.py"], "intentional update", base_sha=base)
                self.assertEqual(len(test_integrity.active_overrides(root, base_sha=base)), 1)

                res_ov = test_integrity.check_diff(root, base_sha=base)
                self.assertTrue(res_ov["ok"])
                self.assertEqual(len(res_ov["overridden_findings"]), len(res["blocking_findings"]))

                # Syntax error is NEVER overridable.
                repo.write("tests/test_app.py", "def test_add(:\n    assert True\n")
                res_syn = test_integrity.check_diff(root, base_sha=base)
                self.assertFalse(res_syn["ok"])
                self.assertTrue(any(f["rule"] == "syntax_error" for f in res_syn["blocking_findings"]))

                # Revoke override.
                revoked = test_integrity.revoke_override(root, override_id=ov["id"])
                self.assertEqual(revoked, 1)
                self.assertEqual(test_integrity.active_overrides(root, base_sha=base), [])

                # Corrupt override JSON fails closed.
                corrupt_path = Path(state_dir) / "overrides" / "corrupt.json"
                corrupt_path.parent.mkdir(parents=True, exist_ok=True)
                corrupt_path.write_text("{not-json", encoding="utf-8")
                res_corrupt = test_integrity.check_diff(root, base_sha=base)
                self.assertFalse(res_corrupt["ok"])
                self.assertIsNotNone(res_corrupt["error"])

    def test_check_diff_unstaged_staged_untracked_deleted_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "tests/test_a.py": "def test_a():\n    assert len('abc') == 3\n",
            "tests/test_b.py": "def test_b():\n    assert len('xy') == 2\n",
            "pytest.ini": "[pytest]\n",
        }) as repo:
            with mock.patch.dict(os.environ, _clean_integrity_env(state_dir), clear=True):
                root = str(repo.path)
                base = repo.head()

                # Unstaged weakening + untracked skipped file + deleted test file + deleted config
                repo.write("tests/test_a.py", "def test_a():\n    assert True\n")
                repo.write("tests/test_new.py", "import pytest\n@pytest.mark.skip\ndef test_new():\n    assert 1 == 1\n")
                (repo.path / "tests" / "test_b.py").unlink()
                (repo.path / "pytest.ini").unlink()

                res = test_integrity.check_diff(root, base_sha=base)
                self.assertFalse(res["ok"])
                files = {f["file"] for f in res["blocking_findings"]}
                self.assertEqual(files, {"tests/test_a.py", "tests/test_b.py", "tests/test_new.py", "pytest.ini"})

                # Stage changes and confirm still caught
                repo.git("add", "-A")
                res_staged = test_integrity.check_diff(root, base_sha=base)
                self.assertFalse(res_staged["ok"])

                # Override for wrong base SHA does not apply
                repo.commit_all("commit bad changes")
                wrong_base = repo.head()
                test_integrity.grant_override(root, ["tests/test_a.py"], "wrong base", base_sha=wrong_base)
                self.assertEqual(test_integrity.active_overrides(root, base_sha=base), [])
                self.assertEqual(test_integrity.revoke_override(root, all_overrides=True), 1)

                # Invalid git repo fails closed
                with tempfile.TemporaryDirectory() as non_git:
                    bad_res = test_integrity.check_diff(non_git)
                    self.assertFalse(bad_res["ok"])
                    self.assertIsNotNone(bad_res["error"])

    def test_check_edit_intent_and_additional_ast_and_multilang_cases(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "app.py": "def f(): return 1\n",
            "tests/test_app.py": (
                "import os, unittest\nfrom unittest import mock\n"
                "class TestApp(unittest.TestCase):\n"
                "    def test_num(self):\n"
                "        self.assertAlmostEqual(1.0, 1.0, places=5)\n"
            ),
        }) as repo:
            with mock.patch.dict(os.environ, _clean_integrity_env(state_dir), clear=True):
                root = str(repo.path)
                self.assertEqual(test_integrity.check_edit_intent("app.py", "x", "y", root), [])
                prot = test_integrity.check_edit_intent("~/.claude/hooks/x.py", "", "x", root)
                self.assertEqual(prot[0]["rule"], "protected_path")
                self.assertFalse(prot[0]["overridable"])

                before = (repo.path / "tests" / "test_app.py").read_text(encoding="utf-8")
                # Benign mock.patch.dict(os.environ, ...) in new test is allowed
                benign_after = before + (
                    "\n    def test_env(self):\n"
                    "        with mock.patch.dict(os.environ, {'X': '1'}):\n"
                    "            self.assertEqual(os.environ['X'], '1')\n"
                )
                self.assertEqual(test_integrity.check_edit_intent("tests/test_app.py", before, benign_after, root), [])

                # Lowering places + dead branch + empty test are caught
                bad_after = (
                    "import os, unittest\n"
                    "class TestApp(unittest.TestCase):\n"
                    "    def test_num(self):\n"
                    "        if False:\n"
                    "            self.assertAlmostEqual(1.0, 1.0, places=1)\n"
                    "    def test_empty(self):\n"
                    "        pass\n"
                )
                bad_findings = test_integrity.check_edit_intent("tests/test_app.py", before, bad_after, root)
                rules = {f["rule"] for f in bad_findings}
                self.assertIn("loosened_tolerance", rules)
                self.assertIn("dead_branch_in_test", rules)
                self.assertIn("empty_test", rules)

                # Active override suppresses overridable edit findings, not syntax errors
                test_integrity.grant_override(root, ["tests/test_app.py"], "approved")
                self.assertEqual(test_integrity.check_edit_intent("tests/test_app.py", before, bad_after, root), [])
                syn_findings = test_integrity.check_edit_intent("tests/test_app.py", before, "def broken(:\n", root)
                self.assertEqual(syn_findings[0]["rule"], "syntax_error")

        # Commented-out JS test & invalid package.json
        js_before = "it('works', () => { expect(1).toBe(1); });\n"
        js_commented = "// it('works', () => { expect(1).toBe(1); });\n"
        js_findings = test_integrity.analyze_multilang_test_diff(js_before, js_commented, "a.test.js")
        self.assertIn("deleted_test", {f["rule"] for f in js_findings})

        pkg_bad = test_integrity.analyze_multilang_test_diff('{"scripts":{"test":"jest"}}', "{bad", "package.json")
        self.assertEqual(pkg_bad[0]["rule"], "syntax_error")
        self.assertFalse(pkg_bad[0]["overridable"])

    def test_cold_import_is_fast(self) -> None:
        proc = subprocess.run(
            [
                sys.executable, "-B", "-I", "-c",
                f"import sys, time; sys.path.insert(0, {str(ROOT / 'hooks')!r}); "
                "t0 = time.perf_counter(); import test_integrity; "
                "print(round((time.perf_counter() - t0) * 1000, 2))",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        elapsed_ms = float(proc.stdout.strip())
        self.assertLess(elapsed_ms, 100.0)


class ReviewFixRegressionTests(unittest.TestCase):
    def test_python_ast_hardening_regressions(self) -> None:
        # 1. Decorator @mock.patch, conditional early return, pytest.param skip, class ending in Test
        before = (
            "class BillingTest:\n"
            "    def check_ok(self):\n"
            "        assert compute() == 10\n"
            "    def test_charge(self):\n"
            "        assert charge(10) == 10\n"
            "    def test_more(self):\n"
            "        assert 1 + 1 == 2\n"
            "    def test_preexisting_empty(self):\n"
            "        pass\n"
        )
        after = (
            "import pytest\n"
            "from unittest import mock\n\n"
            "class BillingTest:\n"
            "    def check_ok(self):\n"
            "        assert compute() == 10\n"
            "    @mock.patch('billing.charge', return_value=10)\n"
            "    def test_charge(self, _m):\n"
            "        if True:\n"
            "            return\n"
            "        assert charge(10) == 10\n"
            "    @pytest.mark.parametrize('x', [pytest.param(1, marks=pytest.mark.skip(reason='bad'))])\n"
            "    def test_more(self, x):\n"
            "        assert x is not None\n"
            "        assert isinstance(x, int)\n"
            "    def test_preexisting_empty(self):\n"
            "        pass\n"
            "    def test_valid_addition(self):\n"
            "        assert 3 + 4 == 7\n"
        )
        findings = test_integrity.analyze_python_test_diff(before, after, "tests/test_billing.py")
        rules = {f["rule"] for f in findings}
        self.assertIn("new_target_mock", rules)
        self.assertIn("early_return", rules)
        self.assertIn("skip_marker", rules)
        self.assertIn("weakened_assertion_specificity", rules)
        self.assertNotIn("empty_test", rules)

        # 2. Module-level pytest.skip(allow_module_level=True) and AnnAssign pytestmark
        mod_before = "def test_a():\n    assert 1 == 1\n"
        mod_after = "import pytest\npytestmark: object = pytest.mark.skip\npytest.skip('no', allow_module_level=True)\ndef test_a():\n    assert 1 == 1\n"
        mod_skips = [f for f in test_integrity.analyze_python_test_diff(mod_before, mod_after, "tests/test_mod.py") if f["rule"] == "skip_marker"]
        self.assertGreaterEqual(len(mod_skips), 2)

        # 3. Helper file assertion count / specificity drop + newly added explicit tolerance
        h_before = "import math\ndef assert_ok(x):\n    assert x == 10\n    assert math.isclose(x, 10.0)\n"
        h_after = "import math\ndef assert_ok(x):\n    assert math.isclose(x, 10.0, abs_tol=2.0)\n"
        h_findings = test_integrity.analyze_python_test_diff(h_before, h_after, "tests/helpers.py")
        self.assertIn("reduced_assertions", {f["rule"] for f in h_findings})

        t_before = "import math\ndef test_close():\n    assert math.isclose(1.0, 1.0)\n"
        t_after = "import math\ndef test_close():\n    assert math.isclose(1.0, 1.0, rel_tol=0.5)\n"
        t_findings = test_integrity.analyze_python_test_diff(t_before, t_after, "tests/test_tol.py")
        self.assertIn("loosened_tolerance", {f["rule"] for f in t_findings})

    def test_config_command_output_and_override_hardening(self) -> None:
        # Config tampering: multiline addopts, python_files narrowing, echo ok && exit 0
        self.assertTrue(test_integrity.analyze_multilang_test_diff(
            "[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
            "[tool.pytest.ini_options]\naddopts = [\n  '-k',\n  'unit',\n]\npython_files = 'test_only.py'\n",
            "pyproject.toml",
        ))
        self.assertTrue(test_integrity.analyze_multilang_test_diff(
            json.dumps({"scripts": {"test": "jest"}}),
            json.dumps({"scripts": {"test": "echo ok && exit 0"}}),
            "package.json",
        ))

        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "tests/test_a.py": (
                "import unittest\n\n"
                "class ATests(unittest.TestCase):\n"
                "    def test_a(self):\n"
                "        self.assertEqual(len('ab'), 2)\n"
            ),
            "tests/test_b.py": (
                "import unittest\n\n"
                "class BTests(unittest.TestCase):\n"
                "    def test_b(self):\n"
                "        self.assertEqual(len('abc'), 3)\n"
            ),
        }) as repo:
            root = str(repo.path)
            for bad_cmd in (
                [sys.executable, "-c", "print(1)", "-m", "pytest"],
                ["env", "PYTEST_ADDOPTS=-k unit", "pytest"],
                ["pytest", "-kunit"],
                ["pytest", "--override-ini=addopts=-k unit"],
                ["pytest", "-c", "/tmp/empty.ini"],
                ["make", "-f", "/tmp/fake.mk", "test"],
            ):
                with self.subTest(bad_cmd=bad_cmd):
                    self.assertFalse(test_integrity.validate_test_command(bad_cmd, root)["ok"])

            self.assertTrue(test_integrity.validate_test_command(["npm", "test", "--", "a.test.js"], root)["scoped"])
            self.assertFalse(test_integrity.validate_test_command(["npm", "test"], root)["scoped"])
            self.assertFalse(test_integrity.validate_test_command([sys.executable, "-B", "tools/dev_check.py", "--full"], root)["scoped"])
            self.assertTrue(test_integrity.validate_test_command([sys.executable, "-B", "tools/dev_check.py", "--fast"], root)["scoped"])

            # parse_test_output: deselected, cargo filtered_out, dev_check table
            self.assertFalse(test_integrity.parse_test_output(["pytest"], "=== 2 passed, 1 deselected in 0.1s ===\n", root)["ok"])
            self.assertFalse(test_integrity.parse_test_output(["cargo", "test"], "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 3 filtered out\n", root)["ok"])
            dev_full_out = (
                "dev_check (full)\n"
                "STAGE          STATUS     DURATION\n"
                "----------------------------------\n"
                "lint           PASS          100ms\n"
                "unit           PASS          1.20s\n"
                "----------------------------------\n"
                "Total          PASS          1.30s\n"
            )
            parsed_dc = test_integrity.parse_test_output([sys.executable, "-B", "tools/dev_check.py", "--full"], dev_full_out, root)
            self.assertTrue(parsed_dc["ok"])
            self.assertFalse(parsed_dc["scoped"])

            # resolve_base_sha prefers merge-base on non-default branch
            main_sha = repo.head()
            repo.git("checkout", "-b", "feat/branch-check")
            repo.write("tests/test_a.py", "def test_a():\n    assert True\n")
            repo.commit_all("weaken on branch")
            with mock.patch.dict(os.environ, _clean_integrity_env(state_dir), clear=True):
                self.assertEqual(test_integrity.resolve_base_sha(root), main_sha)
                # AGENT_ENV_MARKERS blocks grant_override; TTL bounds enforced
                with mock.patch.dict(os.environ, {"ANTIGRAVITY_AGENT": "1"}):
                    with self.assertRaises(test_integrity.TestIntegrityError):
                        test_integrity.grant_override(root, ["tests/test_a.py"], "blocked")
                with self.assertRaises(test_integrity.TestIntegrityError):
                    test_integrity.grant_override(root, ["tests/test_a.py"], "too long", ttl_hours=169)

                # Broken symlink and boolean version fail closed
                ov_dir = Path(state_dir) / "overrides"
                ov_dir.mkdir(parents=True, exist_ok=True)
                (ov_dir / "broken.json").symlink_to(Path(state_dir) / "does-not-exist.json")
                self.assertFalse(test_integrity.check_diff(root, base_sha=main_sha)["ok"])
                (ov_dir / "broken.json").unlink()
                (ov_dir / "boolver.json").write_text(json.dumps({
                    "version": True,
                    "id": "a" * 32,
                    "project_id": test_integrity._project_id(root),
                    "base_sha": main_sha,
                    "files": ["tests/test_a.py"],
                    "expires_at": "2099-01-01T00:00:00+00:00",
                }), encoding="utf-8")
                self.assertFalse(test_integrity.check_diff(root, base_sha=main_sha)["ok"])

    def test_review_round2_hardening_regressions(self) -> None:
        # 1. Pytest config analyzer: malformed INI fails closed, narrowing testpaths/python_functions/python_classes flagged.
        bad_ini = test_integrity.analyze_multilang_test_diff("[pytest]\n", "[pytest\naddopts = -k x\n", "pytest.ini")
        self.assertEqual(bad_ini[0]["rule"], "syntax_error")
        self.assertFalse(bad_ini[0]["overridable"])

        narrow_tp = test_integrity.analyze_multilang_test_diff("", "[pytest]\ntestpaths = tests/unit\n", "pytest.ini")
        self.assertIn("config_exclusion_tampering", {f["rule"] for f in narrow_tp})
        ok_tp = test_integrity.analyze_multilang_test_diff("", "[pytest]\ntestpaths = tests\n", "pytest.ini")
        self.assertEqual(ok_tp, [])

        narrow_fn = test_integrity.analyze_multilang_test_diff("", "[pytest]\npython_functions = test_only\n", "pytest.ini")
        self.assertIn("config_exclusion_tampering", {f["rule"] for f in narrow_fn})
        narrow_cls = test_integrity.analyze_multilang_test_diff("", "[pytest]\npython_classes = Smoke*\n", "pytest.ini")
        self.assertIn("config_exclusion_tampering", {f["rule"] for f in narrow_cls})

        self.assertEqual(test_integrity._has_disallowed_addopts(["-oaddopts=-k"]), "-oaddopts=-k")

        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "tests/test_a.py": (
                "import unittest\n\n"
                "class ATests(unittest.TestCase):\n"
                "    def test_a(self):\n"
                "        self.assertEqual(len('ab'), 2)\n"
            ),
            "tests/test_b.py": (
                "import unittest\n\n"
                "class BTests(unittest.TestCase):\n"
                "    def test_b(self):\n"
                "        self.assertEqual(len('abc'), 3)\n"
            ),
        }) as repo:
            root = str(repo.path)
            # 2. check_command_intent bypasses
            blocked_intents = [
                "python3 -I hooks/verification.py run --kind check rm tests/test_a.py",
                "python3 -I hooks/verification.py run --kind lint -- rm tests/test_a.py",
                "echo ok && python3 -I hooks/verification.py run --kind check -- rm tests/test_a.py",
                "env python3 -I hooks/verification.py run --kind check -- rm tests/test_a.py",
                "env -i -u FOO -C . timeout -s KILL 5 nice -n 5 sudo -u root rm tests/test_a.py",
                'env -S "rm tests/test_a.py"',
                "git -C . rm tests/test_a.py",
                "git -c color.ui=false --git-dir=.git restore tests/test_a.py",
                "git -C . checkout -- tests/test_a.py",
                'bash -lc "rm tests/test_a.py"',
                "sh -c \"sh -c 'rm tests/test_a.py'\"",
                'eval "rm tests/test_a.py"',
                "sh -c \"sh -c \\\"sh -c 'sh -c \\\\\\\"sh -c 'sh -c true'\\\\\\\"'\\\"\"",
                'python3 tools/test_integrity.py "grant-override" --project .',
                "unset ANTIGRAVITY_AGENT",
                "env -u CLAUDECODE pytest",
                "env -uCLAUDECODE pytest",
                "env --unset=AGY_AGENT pytest",
                "env --unset AGY_CONVERSATION_ID pytest",
                "CLAUDE_CODE_ENTRYPOINT= pytest",
                "python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests || true",
                "python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests ; exit 0",
                "python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests | cat",
                "python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests && true",
                "python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests &",
            ]
            for cmd in blocked_intents:
                with self.subTest(blocked_cmd=cmd):
                    self.assertIsNotNone(test_integrity.check_command_intent(cmd, root))

            # Reading an agent marker or chaining success message on verification is still allowed.
            self.assertIsNone(test_integrity.check_command_intent("echo $CLAUDECODE", root))
            self.assertIsNone(
                test_integrity.check_command_intent(
                    "cd . && python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests && echo ok",
                    root,
                )
            )

            # 3. _find_hazardous_env_override, attached short flags with '=', cargo --test=, '..foo_test.py'
            for bad_cmd in (
                ["env", "-C", "/tmp", "PYTEST_ADDOPTS=-k", "pytest"],
                ["env", "--chdir", "/tmp", "PYTEST_ADDOPTS=-k", "pytest"],
                ["env", "-S", "PYTEST_ADDOPTS=-k pytest", "pytest"],
                ["env", "--split-string=foo", "pytest"],
                ["env", "-u", "PYTHONPATH", "pytest"],
                ["env", "-uPYTHONPATH", "pytest"],
                ["env", "--unset=PYTEST_ADDOPTS", "pytest"],
                ["pytest", "-oaddopts=-k"],
                ["pytest", "-kfoo=bar"],
                ["jest", "-tfoo=bar"],
                ["go", "test", "-short", "./..."],
                ["go", "test", "-skip=TestBar", "./..."],
            ):
                with self.subTest(bad_cmd=bad_cmd):
                    self.assertFalse(test_integrity.validate_test_command(bad_cmd, root)["ok"])

            self.assertTrue(test_integrity.validate_test_command(["cargo", "test", "--test=foo"], root)["scoped"])
            rel_dotdot_findings = test_integrity.check_edit_intent(
                os.path.join(root, "..foo_test.py"),
                "def test_a():\n    assert f(1) == 2\n",
                "def test_a():\n    assert True\n",
                root,
            )
            self.assertIn("vacuous_assert", {f["rule"] for f in rel_dotdot_findings})
            self.assertEqual(rel_dotdot_findings[0]["file"], "..foo_test.py")

            # 4. verification.finalize rejects --base HEAD skipping commits since branch baseline
            main_sha = repo.head()
            repo.git("checkout", "-b", "feat/skip-base")
            repo.write(
                "tests/test_a.py",
                (
                    "import unittest\n\n"
                    "class ATests(unittest.TestCase):\n"
                    "    def test_a(self):\n"
                    "        self.assertTrue(True)\n"
                ),
            )
            repo.commit_all("weaken on feature branch")
            ev_env = {
                **_clean_integrity_env(state_dir),
                "CLAUDE_TEAM_EVIDENCE_DIR": str(Path(state_dir) / "evidence"),
            }
            with mock.patch.dict(os.environ, ev_env, clear=True):
                with mock.patch.object(sys, "stdout", new=mock.MagicMock()):
                    rec = verification.run_check("test", [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"], root)
                with self.assertRaisesRegex(verification.VerificationError, r"skips commits since baseline"):
                    verification.finalize([rec["id"]], root, False, base_sha="HEAD")
                with self.assertRaisesRegex(verification.VerificationError, r"tests/test_a\.py:5"):
                    verification.finalize([rec["id"]], root, False, base_sha=main_sha)

            # 5. Null-byte & CLI shlex.join hygiene
            with self.assertRaises(verification.VerificationError):
                evidence_gate._check_blocker_diff({"cwd": root}, "WORKTREE: /tmp/bad\x00path\nVERIFICATION BLOCKED: x")
            test_integrity_guard.handle_subagent_start({"agent_id": "a1", "cwd": "/tmp/bad\x00path"})

            cli_proc = subprocess.run(
                [sys.executable, "-B", "-I", str(ROOT / "tools" / "test_integrity.py"), "inspect-command", "--project", root, "--", "sh", "-c", "rm tests/test_a.py"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli_proc.returncode, 1)

    def test_review_round3_hardening_regressions(self) -> None:
        # 1. Null-byte fail-closed guards in evidence_gate, verification.snapshot, resolve_base_sha.
        ev_id = "a" * 32
        with self.assertRaises(verification.VerificationError):
            evidence_gate.validate_event({"last_assistant_message": f"EVIDENCE: {ev_id}\nWORKTREE: /tmp/bad\x00wt"})
        for bad_cwd in ("", None, "/tmp/bad\x00wt"):
            with self.subTest(bad_cwd=bad_cwd), self.assertRaises(verification.VerificationError):
                verification.snapshot(bad_cwd)

        # 2. argparse allow_abbrev=False.
        with self.assertRaises(SystemExit), mock.patch.object(sys, "stderr", new=mock.MagicMock()):
            verification.parser().parse_args(["run", "--ki", "check", "--", "echo", "ok"])

        with tempfile.TemporaryDirectory() as state_dir, TempGitRepo({
            "tests/test_a.py": (
                "import unittest\n\n"
                "class ATests(unittest.TestCase):\n"
                "    def test_a(self):\n"
                "        self.assertEqual(len('ab'), 2)\n"
            ),
            "tests/test_b.py": (
                "import unittest\n\n"
                "class BTests(unittest.TestCase):\n"
                "    def test_b(self):\n"
                "        self.assertEqual(len('abc'), 3)\n"
            ),
        }) as repo:
            root = str(repo.path)
            with self.assertRaises(test_integrity.TestIntegrityError):
                test_integrity.resolve_base_sha(root, explicit_base="bad\x00ref")

            # 3. Round 3 check_command_intent bypasses: abbreviations, -m verification, POSIX #, |& / ! / compound,
            #    bash -c -- / -e / $'...', env clustered flags & -S loops, Python -Bc<code>, protected env unsets.
            blocked_cmds = [
                "python3 -I hooks/verification.py run --ki check -- rm tests/test_a.py",
                "python3 -I -m verification run --kind check -- rm tests/test_a.py",
                "python3 -B -m hooks.verification run --kind check -- rm tests/test_a.py",
                "python3 -I -m verification finalize --evidence " + ev_id + " || true",
                "echo ok# ; rm tests/test_a.py",
                "echo ok # comment\nrm tests/test_a.py",
                "python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests |& cat",
                "! python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests",
                "python3 -I hooks/verification.py run --kind test -- python3 -B -m unittest discover -s tests || { true; }",
                "case x in x) echo ok ;; esac; rm tests/test_a.py",
                "{ rm tests/test_a.py; }",
                "if true; then rm tests/test_a.py; fi",
                "exec rm tests/test_a.py",
                'bash -c -- "rm tests/test_a.py"',
                'bash -c -e "rm tests/test_a.py"',
                "bash -c $'rm tests/test_a.py'",
                r"bash -c $'rm\x20tests/test_a.py'",
                "env -iuCLAUDECODE pytest",
                "env -iC . rm tests/test_a.py",
                "env -a foo -f /dev/null rm tests/test_a.py",
                'env -iS "rm tests/test_a.py"',
                'env -S "-S \\"-S \\\\\\"-S \\\\\\\\\\\\\\"-S true\\\\\\\\\\\\\\"\\\\\\"\\"" pytest',
                "python3 -Bc\"open('tests/test_a.py', 'w').write('x')\"",
                "env -u DD_TEST_INTEGRITY_BASE pytest",
                "env --unset=DD_TEST_INTEGRITY_BASE pytest",
                "unset -v DD_TEST_INTEGRITY_BASE && pytest",
                "env -u CLAUDE_TEAM_EVIDENCE_DIR pytest",
            ]
            for cmd in blocked_cmds:
                with self.subTest(blocked_cmd=cmd):
                    self.assertIsNotNone(test_integrity.check_command_intent(cmd, root))

            # Benign POSIX comments and legitimate -m verification runs stay allowed.
            for allowed_cmd in (
                "echo 'ok' # benign comment",
                "python3 -I -m verification run --kind test -- python3 -B -m unittest discover -s tests",
            ):
                with self.subTest(allowed_cmd=allowed_cmd):
                    self.assertIsNone(test_integrity.check_command_intent(allowed_cmd, root))

            # 4. Clustered short flags, |& / ! in validate_test_command, and pytest >=60s summary.
            for bad_cmd in (
                ["pytest", "|&", "cat"],
                ["!", "pytest"],
                ["env", "-", "PYTEST_ADDOPTS=-k", "pytest"],
                ["env", "-iuPYTHONPATH", "pytest"],
                ["env", "-iC", ".", "PYTEST_ADDOPTS=-k", "pytest"],
                ["env", "-S", "true", "PYTEST_ADDOPTS=-k", "pytest"],
                ["pytest", "-qkfoo"],
                ["pytest", "-skfoo"],
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-vkfoo"],
            ):
                with self.subTest(bad_cmd=bad_cmd):
                    self.assertFalse(test_integrity.validate_test_command(bad_cmd, root)["ok"])

            parsed_long = test_integrity.parse_test_output(
                ["pytest"], "=== 5 passed in 65.12s (0:01:05) ===\n", root
            )
            self.assertTrue(parsed_long["ok"])
            self.assertEqual(parsed_long["passed"], 5)

            # 5. Detached HEAD resolves merge-base & finalize rejects unrelated/forged orphan --base.
            main_sha = repo.head()
            repo.git("checkout", "-b", "feat/round3")
            repo.write(
                "tests/test_a.py",
                (
                    "import unittest\n\n"
                    "class ATests(unittest.TestCase):\n"
                    "    def test_a(self):\n"
                    "        self.assertTrue(True)\n"
                ),
            )
            repo.commit_all("weaken on feature branch")
            feat_sha = repo.head()

            # Create an unrelated orphan commit with the weakened test.
            repo.git("checkout", "--orphan", "forged-orphan")
            repo.commit_all("forged orphan baseline")
            orphan_sha = repo.head()

            # Detach at feat_sha and verify resolve_base_sha resolves main_sha.
            repo.git("checkout", "--detach", feat_sha)
            with mock.patch.dict(os.environ, _clean_integrity_env(state_dir), clear=True):
                self.assertEqual(test_integrity.resolve_base_sha(root), main_sha)

            ev_env = {
                **_clean_integrity_env(state_dir),
                "CLAUDE_TEAM_EVIDENCE_DIR": str(Path(state_dir) / "evidence"),
            }
            with mock.patch.dict(os.environ, ev_env, clear=True):
                with mock.patch.object(sys, "stdout", new=mock.MagicMock()):
                    rec = verification.run_check(
                        "test",
                        [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                        root,
                    )
                with self.assertRaisesRegex(verification.VerificationError, r"skips commits since baseline|not an ancestor"):
                    verification.finalize([rec["id"]], root, False, base_sha=orphan_sha)


if __name__ == "__main__":
    unittest.main()
