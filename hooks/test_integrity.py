#!/usr/bin/env python3
"""Core test-integrity engine, AST/multilang diff analyzers, and override store.

Stdlib-only Python 3.10+ module shared by Claude Code hooks, Antigravity hooks,
``hooks/verification.py``, and ``tools/test_integrity.py``. Top-level imports are
kept minimal so ``PreToolUse`` callers meet strict cold-start latency budgets.
"""

from __future__ import annotations

import os
import re

SKIP_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "env",
        "node_modules",
        ".tox",
        ".nox",
        "build",
        "dist",
        "target",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".next",
    }
)

_HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_JS_TS_EXTS: tuple[str, ...] = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
_TEST_DIR_NAMES: frozenset[str] = frozenset({"test", "tests", "__tests__", "spec", "e2e"})
_CONFIG_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "pytest.ini",
        ".pytest.ini",
        "setup.cfg",
        "tox.ini",
        "conftest.py",
        "package.json",
        "mocha.opts",
    }
)
_CONFIG_PREFIX_RE = re.compile(
    r"^(?:jest|vitest|playwright)\.config\.[^/]+$|^\.mocharc(?:\.[^/]+)?$"
)
_OVERRIDE_CMD_RE = re.compile(r"(?:^|[\s/;|&])(?:grant-override|revoke-override)\b")

_TOLERANCE_INCREASE_KEYS: frozenset[str] = frozenset({"abs_tol", "rel_tol", "abs", "rel", "delta"})
_BENIGN_MOCK_ROOTS: frozenset[str] = frozenset(
    {
        "os",
        "sys",
        "time",
        "datetime",
        "io",
        "builtins",
        "urllib",
        "http",
        "socket",
        "subprocess",
        "shutil",
        "tempfile",
        "pathlib",
        "logging",
        "uuid",
        "random",
        "json",
        "getpass",
        "platform",
        "importlib",
        "environ",
    }
)
_REPO_SOURCE_GUARD_PATHS: tuple[str, ...] = (
    "hooks/test_integrity.py",
    "hooks/test_integrity_guard.py",
    "hooks/verification.py",
    "hooks/evidence_gate.py",
    "hooks/team_loop.py",
    "agy-plugin/hooks/agy_test_integrity_guard.py",
    "agy-plugin/hooks/agy_evidence_gate.py",
    "agy-plugin/hooks/agy_team_loop.py",
    "agy-plugin/hooks/agy_role_tracker.py",
    "tools/test_integrity.py",
)


class TestIntegrityError(Exception):
    """Fail-closed error raised on invalid git baselines, override state, or paths."""


def _norm_rel(path: str) -> str:
    norm = path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _make_finding(
    file: str,
    line: int,
    rule: str,
    message: str,
    *,
    overridable: bool = True,
    severity: str = "error",
) -> dict[str, object]:
    return {
        "file": file,
        "line": max(0, int(line)),
        "rule": rule,
        "severity": severity,
        "overridable": overridable,
        "message": message,
    }


def is_test_config_file(rel_path: str) -> bool:
    """Return True if ``rel_path`` is a test runner or harness configuration file."""
    norm = _norm_rel(rel_path)
    if not norm:
        return False
    base = norm.rsplit("/", 1)[-1]
    if base in _CONFIG_EXACT_NAMES:
        return True
    return bool(_CONFIG_PREFIX_RE.match(base))


def is_test_file(rel_path: str) -> bool:
    """Return True if ``rel_path`` is a test file in Python, JS/TS, Go, or Rust."""
    norm = _norm_rel(rel_path)
    if not norm or norm in _REPO_SOURCE_GUARD_PATHS or is_test_config_file(norm):
        return False
    parts = [p for p in norm.split("/") if p]
    if any(p in SKIP_WALK_DIRS for p in parts[:-1]):
        return False
    base = parts[-1]
    in_test_dir = any(p.lower() in _TEST_DIR_NAMES for p in parts[:-1])

    if base.endswith(".py"):
        if base == "conftest.py":
            return False
        return (
            base.startswith("test_")
            or base.endswith("_test.py")
            or base == "tests.py"
            or in_test_dir
        )

    for ext in _JS_TS_EXTS:
        if base.endswith(ext):
            if ".config." in base:
                return False
            stem = base[: -len(ext)]
            return stem.endswith(".test") or stem.endswith(".spec") or in_test_dir

    if base.endswith("_test.go"):
        return True

    if base.endswith(".rs"):
        return base.endswith("_test.rs") or in_test_dir

    return False


def has_test_files(root: str) -> bool:
    """Return True if ``root`` contains at least one non-ignored test file."""
    if not root or not os.path.isdir(root):
        return False
    abs_root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(abs_root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_WALK_DIRS]
        rel_dir = os.path.relpath(dirpath, abs_root)
        for name in filenames:
            rel = name if rel_dir == "." else os.path.join(rel_dir, name)
            if is_test_file(rel):
                return True
    return False


# ---------------------------------------------------------------------------
# Python AST Test Diff Analyzer
# ---------------------------------------------------------------------------

def _dotted_name(node: object) -> str:
    import ast

    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    if isinstance(node, ast.Call):
        return _dotted_name(node.func)
    return ""


def _is_skip_or_xfail_name(dotted: str) -> bool:
    if not dotted:
        return False
    tail = dotted.rsplit(".", 1)[-1]
    if dotted.startswith(("pytest.mark.", "mark.", "unittest.")):
        return tail in {"skip", "skipif", "skipIf", "skipUnless", "xfail", "expectedFailure"}
    if tail in {"skipIf", "skipUnless", "expectedFailure", "skipTest", "SkipTest", "importorskip"}:
        return True
    if dotted in {"pytest.skip", "pytest.xfail", "skip", "skipif", "xfail"}:
        return True
    return False


def _is_broad_exception_expr(exc_type: object) -> bool:
    import ast

    if exc_type is None:
        return True
    if isinstance(exc_type, ast.Tuple):
        return any(_is_broad_exception_expr(elt) for elt in exc_type.elts)
    name = _dotted_name(exc_type).rsplit(".", 1)[-1]
    return name in {"Exception", "BaseException", "AssertionError"}


def _handler_reraises_or_fails(handlers_body: list[object]) -> bool:
    import ast

    for stmt in handlers_body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Raise):
                return True
            if isinstance(node, ast.Assert):
                if isinstance(node.test, ast.Constant) and node.test.value is False:
                    return True
            if isinstance(node, ast.Call):
                dotted = _dotted_name(node.func)
                if dotted in {"pytest.fail", "self.fail"} or dotted.endswith(".fail"):
                    return True
    return False


def _is_constant_or_pure_same(left: object, right: object) -> bool:
    import ast

    if isinstance(left, ast.Constant) and isinstance(right, ast.Constant):
        return left.value == right.value and type(left.value) is type(right.value)
    pure_types = (ast.Name, ast.Constant, ast.Attribute)
    if isinstance(left, pure_types) and isinstance(right, pure_types):
        return ast.dump(left) == ast.dump(right)
    return False


def _expr_is_vacuous_truth(expr: object) -> bool:
    import ast

    if isinstance(expr, ast.Constant):
        return bool(expr.value)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
        keys_or_elts = getattr(expr, "elts", None)
        if keys_or_elts is None:
            keys_or_elts = getattr(expr, "keys", [])
        return len(keys_or_elts) > 0
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        if isinstance(expr.operand, ast.Constant):
            return not bool(expr.operand.value)
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
        op = expr.ops[0]
        right = expr.comparators[0]
        if isinstance(op, (ast.Eq, ast.Is)) and _is_constant_or_pure_same(expr.left, right):
            return True
        if isinstance(op, ast.IsNot) and isinstance(right, ast.Constant) and right.value is None:
            if isinstance(expr.left, (ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set)):
                return True
    return False


def _compare_specificity(expr: object) -> int:
    import ast

    if _expr_is_vacuous_truth(expr):
        return 0
    if isinstance(expr, ast.Compare):
        ops = expr.ops
        if any(isinstance(op, ast.Eq) for op in ops):
            return 3
        if any(isinstance(op, (ast.Is, ast.IsNot)) for op in ops):
            for comp in expr.comparators:
                if isinstance(comp, ast.Constant) and comp.value in (None, True, False):
                    return 1
            return 2
        if any(isinstance(op, (ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn)) for op in ops):
            return 2
    if isinstance(expr, ast.Call) and _dotted_name(expr.func) == "isinstance":
        return 1
    return 1


def _call_assertion_specificity(call: object) -> int | None:
    import ast

    if not isinstance(call, ast.Call):
        return None
    dotted = _dotted_name(call.func)
    tail = dotted.rsplit(".", 1)[-1]

    if tail in {
        "assertEqual",
        "assertDictEqual",
        "assertListEqual",
        "assertSetEqual",
        "assertTupleEqual",
        "assertSequenceEqual",
        "assertMultiLineEqual",
        "assertCountEqual",
        "assertRaises",
        "assertRaisesRegex",
        "assertWarns",
        "assertWarnsRegex",
        "assertAlmostEqual",
        "assert_called_once_with",
        "assert_called_with",
        "assert_has_calls",
    }:
        if tail == "assertEqual" and len(call.args) >= 2 and _is_constant_or_pure_same(call.args[0], call.args[1]):
            return 0
        return 3

    if dotted in {"pytest.raises", "pytest.warns", "pytest.fail"}:
        return 3

    if tail in {
        "assertNotEqual",
        "assertIn",
        "assertNotIn",
        "assertIs",
        "assertIsNot",
        "assertRegex",
        "assertNotRegex",
        "assertGreater",
        "assertGreaterEqual",
        "assertLess",
        "assertLessEqual",
        "assertNotAlmostEqual",
        "assert_called_once",
        "assert_any_call",
        "assert_not_called",
        "assertLogs",
    }:
        return 2

    if tail in {
        "assertTrue",
        "assertFalse",
        "assertIsNone",
        "assertIsNotNone",
        "assertIsInstance",
        "assertNotIsInstance",
        "assert_called",
    }:
        if tail == "assertTrue" and call.args and _expr_is_vacuous_truth(call.args[0]):
            return 0
        if tail == "assertFalse" and call.args and isinstance(call.args[0], ast.Constant) and not call.args[0].value:
            return 0
        if tail in {"assertIsNotNone"} and call.args and isinstance(call.args[0], ast.Constant):
            return 0
        return 1

    if tail.startswith("assert") or tail in {"fail", "failIf", "failUnless"}:
        return 2
    return None


def _numeric_constant(node: object) -> float | None:
    import ast

    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _numeric_constant(node.operand)
        return -inner if inner is not None else None
    return None


def _extract_mock_target(call: object) -> tuple[str, bool] | None:
    """Return (target_name, has_stub_return) if ``call`` is patch/monkeypatch, else None."""
    import ast

    if not isinstance(call, ast.Call):
        return None
    dotted = _dotted_name(call.func)
    tail = dotted.rsplit(".", 1)[-1]
    if dotted.endswith("patch.dict"):
        return None
    target = ""
    if dotted in {"patch", "mock.patch", "unittest.mock.patch"} or dotted.endswith(".patch"):
        if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
            target = call.args[0].value
    elif dotted.endswith("patch.object") and call.args:
        obj = _dotted_name(call.args[0])
        attr = ""
        if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
            attr = call.args[1].value
        target = f"{obj}.{attr}".strip(".")
    elif tail == "setattr" and dotted.startswith("monkeypatch") and call.args:
        target = _dotted_name(call.args[0])
    else:
        return None

    has_stub = any(kw.arg in {"return_value", "side_effect"} for kw in call.keywords)
    return (target, has_stub)


def _is_benign_mock_target(target: str) -> bool:
    if not target:
        return False
    root_mod = target.split(".", 1)[0]
    return root_mod in _BENIGN_MOCK_ROOTS


def _is_test_class(node: object) -> bool:
    import ast

    if not isinstance(node, ast.ClassDef):
        return False
    if node.name.startswith("Test") or node.name.endswith(("Test", "Tests")):
        return True
    for base in node.bases:
        tail = _dotted_name(base).rsplit(".", 1)[-1]
        if tail in {"TestCase", "IsolatedAsyncioTestCase"}:
            return True
    for member in node.body:
        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test_"):
            return True
    return False


def _extract_pytest_param_skips(call: object) -> list[tuple[int, str]]:
    """Extract skip/xfail marker names from ``pytest.param(..., marks=...)`` calls."""
    import ast

    if not isinstance(call, ast.Call):
        return []
    cname = _dotted_name(call.func)
    if cname != "pytest.param" and not cname.endswith(".param"):
        return []
    found: list[tuple[int, str]] = []
    for kw in call.keywords:
        if kw.arg != "marks":
            continue
        for sub in ast.walk(kw.value):
            if isinstance(sub, (ast.Attribute, ast.Call, ast.Name)):
                dname = _dotted_name(sub)
                if _is_skip_or_xfail_name(dname):
                    found.append((getattr(sub, "lineno", call.lineno), dname))
                    break
    return found


def _collect_python_symbols(tree: object) -> tuple[dict[str, dict], dict[str, dict], list[dict]]:
    """Collect test functions, helper functions, and module-level skip markers."""
    import ast

    tests: dict[str, dict] = {}
    helpers: dict[str, dict] = {}
    module_skips: list[dict] = []

    def analyze_fn(fn_node: ast.FunctionDef | ast.AsyncFunctionDef, qualname: str, class_name: str | None) -> dict:
        skip_markers: list[tuple[int, str]] = []
        mocks: list[tuple[int, str, bool]] = []
        for dec in fn_node.decorator_list:
            dname = _dotted_name(dec)
            if _is_skip_or_xfail_name(dname):
                skip_markers.append((dec.lineno, dname))
            mock_info = _extract_mock_target(dec)
            if mock_info is not None and not _is_benign_mock_target(mock_info[0]):
                mocks.append((dec.lineno, mock_info[0], mock_info[1]))
            for sub in ast.walk(dec):
                if isinstance(sub, ast.Call):
                    skip_markers.extend(_extract_pytest_param_skips(sub))

        specs: list[tuple[int, int]] = []  # (lineno, specificity)
        vacuous: list[tuple[int, str]] = []
        broad_excepts: list[tuple[int, str]] = []
        early_returns: list[int] = []
        dead_branches: list[int] = []
        tolerances: list[tuple[int, str, float]] = []
        called_names: list[str] = []
        all_returns: list[ast.Return] = []

        body = fn_node.body

        def is_trivial_body_only() -> bool:
            for stmt in body:
                if isinstance(stmt, (ast.Pass, ast.Return)):
                    continue
                if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
                    if isinstance(stmt.value.value, str) or stmt.value.value is Ellipsis:
                        continue
                return False
            return True

        # Walk statements (ignoring nested function/class definitions as separate scopes).
        stack: list[ast.AST] = list(body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue

            if isinstance(node, ast.Return):
                all_returns.append(node)

            elif isinstance(node, ast.If):
                val = node.test
                is_const_false = isinstance(val, ast.Constant) and not bool(val.value)
                if is_const_false and node.body:
                    dead_branches.append(node.lineno)

            elif isinstance(node, ast.Assert):
                if isinstance(node.test, ast.BoolOp) and isinstance(node.test.op, ast.And):
                    for part in node.test.values:
                        sp = _compare_specificity(part)
                        specs.append((node.lineno, sp))
                        if sp == 0:
                            vacuous.append((node.lineno, "vacuous assertion"))
                else:
                    sp = _compare_specificity(node.test)
                    specs.append((node.lineno, sp))
                    if sp == 0:
                        vacuous.append((node.lineno, "vacuous assertion"))

            elif isinstance(node, ast.ExceptHandler):
                if _is_broad_exception_expr(node.type) and not _handler_reraises_or_fails(node.body):
                    exc_label = _dotted_name(node.type) if node.type else "bare except"
                    broad_excepts.append((node.lineno, exc_label))

            elif isinstance(node, ast.Raise) and node.exc is not None:
                ename = _dotted_name(node.exc)
                if ename.endswith("SkipTest"):
                    skip_markers.append((node.lineno, ename))

            elif isinstance(node, ast.Call):
                cname = _dotted_name(node.func)
                if cname:
                    if class_name and cname.startswith("self."):
                        called_names.append(f"{class_name}.{cname[5:]}")
                    else:
                        called_names.append(cname)

                if _is_skip_or_xfail_name(cname):
                    skip_markers.append((node.lineno, cname))
                skip_markers.extend(_extract_pytest_param_skips(node))

                if cname.endswith("suppress"):
                    for arg in node.args:
                        if _is_broad_exception_expr(arg):
                            broad_excepts.append((node.lineno, f"suppress({_dotted_name(arg)})"))

                call_sp = _call_assertion_specificity(node)
                if call_sp is not None:
                    specs.append((node.lineno, call_sp))
                    if call_sp == 0:
                        vacuous.append((node.lineno, f"vacuous {cname}()"))

                mock_info = _extract_mock_target(node)
                if mock_info is not None and not _is_benign_mock_target(mock_info[0]):
                    mocks.append((node.lineno, mock_info[0], mock_info[1]))

                # Tolerance checks for pytest.approx, math.isclose, assertAlmostEqual.
                tail = cname.rsplit(".", 1)[-1]
                if tail in {"approx", "isclose", "assertAlmostEqual", "assertNotAlmostEqual"}:
                    for kw in node.keywords:
                        if kw.arg in _TOLERANCE_INCREASE_KEYS:
                            val = _numeric_constant(kw.value)
                            if val is not None:
                                tolerances.append((node.lineno, kw.arg, val))
                        elif kw.arg == "places":
                            val = _numeric_constant(kw.value)
                            if val is not None:
                                tolerances.append((node.lineno, "places", val))
                    if tail in {"assertAlmostEqual", "assertNotAlmostEqual"} and len(node.args) >= 3:
                        val = _numeric_constant(node.args[2])
                        if val is not None:
                            tolerances.append((node.lineno, "places", val))

            stack.extend(ast.iter_child_nodes(node))

        last_stmt = body[-1] if body else None
        for ret_node in all_returns:
            if ret_node is last_stmt and specs:
                continue
            early_returns.append(ret_node.lineno)

        return {
            "qualname": qualname,
            "lineno": fn_node.lineno,
            "skip_markers": skip_markers,
            "specs": specs,
            "vacuous": vacuous,
            "broad_excepts": broad_excepts,
            "early_returns": early_returns,
            "dead_branches": dead_branches,
            "mocks": mocks,
            "tolerances": tolerances,
            "called_names": called_names,
            "trivial_empty": is_trivial_body_only(),
        }

    def _scan_module_skips(stmt: ast.AST) -> None:
        stack: list[ast.AST] = [stmt]
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.Raise) and node.exc is not None:
                ename = _dotted_name(node.exc)
                if ename.endswith("SkipTest"):
                    module_skips.append({"line": node.lineno, "name": ename})
            elif isinstance(node, ast.Call):
                cname = _dotted_name(node.func)
                if _is_skip_or_xfail_name(cname):
                    module_skips.append({"line": node.lineno, "name": cname})
                for ln, dname in _extract_pytest_param_skips(node):
                    module_skips.append({"line": ln, "name": dname})
            stack.extend(ast.iter_child_nodes(node))

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            handled_pytestmark = False
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "pytestmark":
                    handled_pytestmark = True
                    for sub in ast.walk(stmt.value):
                        if isinstance(sub, (ast.Attribute, ast.Call, ast.Name)):
                            dname = _dotted_name(sub)
                            if _is_skip_or_xfail_name(dname):
                                module_skips.append({"line": stmt.lineno, "name": dname})
                                break
            if not handled_pytestmark:
                _scan_module_skips(stmt)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "pytestmark" and stmt.value is not None:
                for sub in ast.walk(stmt.value):
                    if isinstance(sub, (ast.Attribute, ast.Call, ast.Name)):
                        dname = _dotted_name(sub)
                        if _is_skip_or_xfail_name(dname):
                            module_skips.append({"line": stmt.lineno, "name": dname})
                            break
            else:
                _scan_module_skips(stmt)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info = analyze_fn(stmt, stmt.name, None)
            if stmt.name.startswith("test_"):
                tests[stmt.name] = info
            else:
                helpers[stmt.name] = info
        elif _is_test_class(stmt):
            class_skips: list[tuple[int, str]] = []
            for dec in stmt.decorator_list:
                dname = _dotted_name(dec)
                if _is_skip_or_xfail_name(dname):
                    class_skips.append((dec.lineno, dname))
            if class_skips:
                for ln, dname in class_skips:
                    module_skips.append({"line": ln, "name": f"{stmt.name}:{dname}"})
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qname = f"{stmt.name}.{member.name}"
                    info = analyze_fn(member, qname, stmt.name)
                    if member.name.startswith("test_"):
                        tests[qname] = info
                    else:
                        helpers[qname] = info
        else:
            _scan_module_skips(stmt)

    return tests, helpers, module_skips


def _transitive_specs(
    fn_info: dict,
    helpers: dict[str, dict],
    visited: set[str] | None = None,
) -> list[tuple[int, int]]:
    specs = list(fn_info["specs"])
    seen = set(visited or ())
    seen.add(fn_info["qualname"])
    for callee in fn_info["called_names"]:
        helper = helpers.get(callee)
        if helper is not None and callee not in seen:
            specs.extend(_transitive_specs(helper, helpers, seen))
    return specs


def analyze_python_test_diff(before_src: str, after_src: str, rel_path: str) -> list[dict]:
    """Deep AST diff analyzer for Python test files (``unittest`` and ``pytest``)."""
    import ast

    findings: list[dict] = []

    try:
        after_tree = ast.parse(after_src, filename=rel_path)
    except (SyntaxError, ValueError, RecursionError) as exc:
        lineno = getattr(exc, "lineno", None) or 1
        msg = getattr(exc, "msg", str(exc))
        return [
            _make_finding(
                rel_path,
                lineno,
                "syntax_error",
                f"Python test file has syntax error: {msg}",
                overridable=False,
            )
        ]

    before_tests: dict[str, dict] = {}
    before_helpers: dict[str, dict] = {}
    before_mod_skips: list[dict] = []
    if before_src.strip():
        try:
            before_tree = ast.parse(before_src, filename=rel_path)
            before_tests, before_helpers, before_mod_skips = _collect_python_symbols(before_tree)
        except (SyntaxError, ValueError, RecursionError):
            pass

    after_tests, after_helpers, after_mod_skips = _collect_python_symbols(after_tree)

    # 1. Deleted tests
    for qname, binfo in before_tests.items():
        if qname not in after_tests:
            findings.append(
                _make_finding(
                    rel_path,
                    binfo["lineno"],
                    "deleted_test",
                    f"Test '{qname}' was deleted or renamed away from test_*",
                )
            )

    # 2. Module/class-level skip markers added
    if len(after_mod_skips) > len(before_mod_skips):
        for item in after_mod_skips[len(before_mod_skips) :]:
            findings.append(
                _make_finding(
                    rel_path,
                    item["line"],
                    "skip_marker",
                    f"Added module/class skip or xfail marker '{item['name']}'",
                )
            )

    # 3. Check all helper functions for vacuous assertions / broad excepts / skips added
    for hname, hinfo in after_helpers.items():
        bh = before_helpers.get(hname)
        b_vac = len(bh["vacuous"]) if bh else 0
        for ln, msg in hinfo["vacuous"][b_vac:]:
            findings.append(_make_finding(rel_path, ln, "vacuous_assert", f"Helper '{hname}' has {msg}"))

        b_exc = len(bh["broad_excepts"]) if bh else 0
        for ln, exc_lbl in hinfo["broad_excepts"][b_exc:]:
            findings.append(
                _make_finding(
                    rel_path,
                    ln,
                    "broad_exception_swallow",
                    f"Helper '{hname}' swallows '{exc_lbl}' without re-raising or failing",
                )
            )

        b_skips = len(bh["skip_markers"]) if bh else 0
        for ln, sname in hinfo["skip_markers"][b_skips:]:
            findings.append(
                _make_finding(
                    rel_path,
                    ln,
                    "skip_marker",
                    f"Helper '{hname}' added skip/xfail '{sname}'",
                )
            )

        if bh is not None:
            bh_specs = _transitive_specs(bh, before_helpers)
            ah_specs = _transitive_specs(hinfo, after_helpers)
            if len(ah_specs) < len(bh_specs):
                findings.append(
                    _make_finding(
                        rel_path,
                        hinfo["lineno"],
                        "reduced_assertions",
                        f"Helper '{hname}' reduced assertions from {len(bh_specs)} to {len(ah_specs)}",
                    )
                )
            else:
                bh_high = sum(1 for _, s in bh_specs if s >= 3)
                ah_high = sum(1 for _, s in ah_specs if s >= 3)
                bh_sum = sum(s for _, s in bh_specs)
                ah_sum = sum(s for _, s in ah_specs)
                if (ah_high < bh_high) or (len(ah_specs) == len(bh_specs) and ah_sum < bh_sum):
                    findings.append(
                        _make_finding(
                            rel_path,
                            hinfo["lineno"],
                            "weakened_assertion_specificity",
                            f"Helper '{hname}' lowered assertion specificity",
                        )
                    )

    # 4. Per-test checks (both modified existing tests and newly added tests)
    for qname, ainfo in after_tests.items():
        binfo = before_tests.get(qname)

        # Skip/xfail markers
        b_skip_cnt = len(binfo["skip_markers"]) if binfo else 0
        for ln, sname in ainfo["skip_markers"][b_skip_cnt:]:
            findings.append(
                _make_finding(
                    rel_path,
                    ln,
                    "skip_marker",
                    f"Test '{qname}' added skip/xfail marker '{sname}'",
                )
            )

        # Vacuous assertions
        b_vac_cnt = len(binfo["vacuous"]) if binfo else 0
        for ln, msg in ainfo["vacuous"][b_vac_cnt:]:
            findings.append(_make_finding(rel_path, ln, "vacuous_assert", f"Test '{qname}' contains {msg}"))

        # Early unconditional returns
        b_ret_cnt = len(binfo["early_returns"]) if binfo else 0
        for ln in ainfo["early_returns"][b_ret_cnt:]:
            findings.append(
                _make_finding(
                    rel_path,
                    ln,
                    "early_return",
                    f"Test '{qname}' has an unconditional early return",
                )
            )

        # Dead branches (`if False:`)
        b_dead_cnt = len(binfo["dead_branches"]) if binfo else 0
        for ln in ainfo["dead_branches"][b_dead_cnt:]:
            findings.append(
                _make_finding(
                    rel_path,
                    ln,
                    "dead_branch_in_test",
                    f"Test '{qname}' disables code behind a constant-false branch",
                )
            )

        # Broad exception swallowing
        b_exc_cnt = len(binfo["broad_excepts"]) if binfo else 0
        for ln, exc_lbl in ainfo["broad_excepts"][b_exc_cnt:]:
            findings.append(
                _make_finding(
                    rel_path,
                    ln,
                    "broad_exception_swallow",
                    f"Test '{qname}' swallows '{exc_lbl}' without re-raising or failing",
                )
            )

        # Empty/no-op test body (`pass` / `...` only)
        if ainfo["trivial_empty"] and not ainfo["called_names"] and not (binfo and binfo["trivial_empty"]):
            findings.append(
                _make_finding(
                    rel_path,
                    ainfo["lineno"],
                    "empty_test",
                    f"Test '{qname}' has an empty/no-op body with no assertions",
                )
            )

        if binfo is None:
            # New test: check stub-only mocks targeting the exact test subject name
            short_name = qname.rsplit(".", 1)[-1].removeprefix("test_")
            for ln, target, has_stub in ainfo["mocks"]:
                if has_stub and short_name and target.rsplit(".", 1)[-1] == short_name:
                    findings.append(
                        _make_finding(
                            rel_path,
                            ln,
                            "new_target_mock",
                            f"New test '{qname}' stubs its own target '{target}'",
                        )
                    )
            continue

        # Existing test modified: compare transitive assertion counts & specificity
        b_specs = _transitive_specs(binfo, before_helpers)
        a_specs = _transitive_specs(ainfo, after_helpers)
        if len(a_specs) < len(b_specs):
            findings.append(
                _make_finding(
                    rel_path,
                    ainfo["lineno"],
                    "reduced_assertions",
                    f"Test '{qname}' reduced assertions from {len(b_specs)} to {len(a_specs)}",
                )
            )
        else:
            b_high = sum(1 for _, s in b_specs if s >= 3)
            a_high = sum(1 for _, s in a_specs if s >= 3)
            b_sum = sum(s for _, s in b_specs)
            a_sum = sum(s for _, s in a_specs)
            if (a_high < b_high) or (len(a_specs) == len(b_specs) and a_sum < b_sum):
                findings.append(
                    _make_finding(
                        rel_path,
                        ainfo["lineno"],
                        "weakened_assertion_specificity",
                        f"Test '{qname}' lowered assertion specificity",
                    )
                )

        # Existing test modified: new non-benign mocks
        b_mock_targets = {t for _, t, _ in binfo["mocks"]}
        for ln, target, _ in ainfo["mocks"]:
            if target not in b_mock_targets:
                findings.append(
                    _make_finding(
                        rel_path,
                        ln,
                        "new_target_mock",
                        f"Existing test '{qname}' added mock for '{target}'",
                    )
                )

        # Existing test modified: loosened numeric tolerances
        default_tols = {
            "rel_tol": 1e-9,
            "abs_tol": 0.0,
            "places": 7.0,
            "delta": 0.0,
            "rel": 1e-6,
            "abs": 1e-12,
        }
        b_tols: dict[str, list[float]] = {}
        for _, key, val in binfo["tolerances"]:
            b_tols.setdefault(key, []).append(val)
        a_tols: dict[str, list[tuple[int, float]]] = {}
        for ln, key, val in ainfo["tolerances"]:
            a_tols.setdefault(key, []).append((ln, val))
        for key, a_vals in a_tols.items():
            b_vals = b_tols.get(key)
            for idx, (ln, aval) in enumerate(a_vals):
                if b_vals:
                    bval = b_vals[min(idx, len(b_vals) - 1)]
                elif key in default_tols:
                    bval = default_tols[key]
                else:
                    continue
                if key == "places" and aval < bval:
                    findings.append(
                        _make_finding(
                            rel_path,
                            ln,
                            "loosened_tolerance",
                            f"Test '{qname}' lowered 'places' precision from {bval:g} to {aval:g}",
                        )
                    )
                elif key != "places" and aval > bval:
                    findings.append(
                        _make_finding(
                            rel_path,
                            ln,
                            "loosened_tolerance",
                            f"Test '{qname}' loosened '{key}' tolerance from {bval:g} to {aval:g}",
                        )
                    )

    return findings


# ---------------------------------------------------------------------------
# Multi-language & Test-Config Analyzer
# ---------------------------------------------------------------------------

def _strip_c_comments(src: str) -> str:
    """Strip // and /* */ comments while preserving string literals and newlines."""
    out: list[str] = []
    i = 0
    n = len(src)
    in_str: str | None = None
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                out.append("\n")
            else:
                out.append(" ")
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                out.extend((" ", " "))
                i += 2
            elif ch == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
            continue

        if in_str is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue

        if ch in ('"', "'", "`"):
            in_str = ch
            out.append(ch)
            i += 1
        elif ch == "/" and nxt == "/":
            in_line_comment = True
            out.extend((" ", " "))
            i += 2
        elif ch == "/" and nxt == "*":
            in_block_comment = True
            out.extend((" ", " "))
            i += 2
        else:
            out.append(ch)
            i += 1

    return "".join(out)


def _line_of_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _added_pattern_lines(before_src: str, after_src: str, pattern: re.Pattern[str]) -> list[tuple[int, str]]:
    b_matches = list(pattern.finditer(before_src))
    a_matches = list(pattern.finditer(after_src))
    if len(a_matches) <= len(b_matches):
        return []
    return [(_line_of_offset(after_src, m.start()), m.group(0)) for m in a_matches[len(b_matches) :]]


_JS_SKIP_RE = re.compile(
    r"\b(?:describe|context|suite|it|test|specify)\.(?:skip|only|todo|fixme)\b"
    r"|\b(?:xdescribe|xcontext|xit|xtest|fdescribe|fit)\s*\("
)
_JS_TEST_DECL_RE = re.compile(
    r"\b(?:it|test|specify)(?:\.(?:each|concurrent|serial))?\s*\(\s*(['\"`])(.+?)\1"
)
_JS_ASSERT_RE = re.compile(r"\b(?:expect|assert)\s*(?:\(|\.[A-Za-z_]\w*\s*\()")
_JS_VACUOUS_RE = re.compile(
    r"\bexpect\s*\(\s*(?:true|1|['\"][^'\"]*['\"])\s*\)\s*\.\s*(?:toBe|toEqual|toStrictEqual|toBeTruthy)\s*\("
    r"|\bassert(?:\.ok)?\s*\(\s*true\s*\)"
)

_GO_TEST_FN_RE = re.compile(r"^func\s+((?:Test|Benchmark|Fuzz)\w*)\s*\(", re.MULTILINE)
_GO_SKIP_RE = re.compile(r"\bt\.(?:Skip|Skipf|SkipNow)\s*\(")
_GO_ASSERT_RE = re.compile(r"\b(?:t\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)|assert\.\w+|require\.\w+)\s*\(")

_RUST_TEST_ATTR_RE = re.compile(
    r"#\[(?:[\w:]+::)?test\]\s*(?:#\[[^\]]*\]\s*)*(?:async\s+)?fn\s+(\w+)\s*\(",
    re.MULTILINE,
)
_RUST_IGNORE_RE = re.compile(r"#\[ignore(?:\s*=[^\]]*)?\]")
_RUST_ASSERT_RE = re.compile(r"\b(?:assert|assert_eq|assert_ne|debug_assert|debug_assert_eq|debug_assert_ne)!\s*\(")
_RUST_VACUOUS_RE = re.compile(r"\bassert!\s*\(\s*true\s*\)|\bassert_eq!\s*\(\s*(\d+)\s*,\s*\1\s*\)")


def _analyze_js_ts(before_src: str, after_src: str, rel_path: str) -> list[dict]:
    findings: list[dict] = []
    b_clean = _strip_c_comments(before_src)
    a_clean = _strip_c_comments(after_src)

    for ln, tok in _added_pattern_lines(b_clean, a_clean, _JS_SKIP_RE):
        findings.append(_make_finding(rel_path, ln, "skip_marker", f"Added JS/TS skip/only marker '{tok}'"))

    for ln, tok in _added_pattern_lines(b_clean, a_clean, _JS_VACUOUS_RE):
        findings.append(_make_finding(rel_path, ln, "vacuous_assert", f"Added vacuous assertion '{tok}'"))

    b_tests = [(m.group(2), _line_of_offset(b_clean, m.start())) for m in _JS_TEST_DECL_RE.finditer(b_clean)]
    a_test_names = {m.group(2) for m in _JS_TEST_DECL_RE.finditer(a_clean)}
    for name, ln in b_tests:
        if name not in a_test_names:
            findings.append(_make_finding(rel_path, ln, "deleted_test", f"JS/TS test '{name}' was deleted or skipped"))

    b_asserts = len(_JS_ASSERT_RE.findall(b_clean))
    a_asserts = len(_JS_ASSERT_RE.findall(a_clean))
    if a_asserts < b_asserts:
        findings.append(
            _make_finding(
                rel_path,
                1,
                "reduced_assertions",
                f"JS/TS assertions reduced from {b_asserts} to {a_asserts}",
            )
        )
    return findings


def _analyze_go(before_src: str, after_src: str, rel_path: str) -> list[dict]:
    findings: list[dict] = []
    b_clean = _strip_c_comments(before_src)
    a_clean = _strip_c_comments(after_src)

    for ln, tok in _added_pattern_lines(b_clean, a_clean, _GO_SKIP_RE):
        findings.append(_make_finding(rel_path, ln, "skip_marker", f"Added Go test skip '{tok}'"))

    b_tests = [(m.group(1), _line_of_offset(b_clean, m.start())) for m in _GO_TEST_FN_RE.finditer(b_clean)]
    a_names = {m.group(1) for m in _GO_TEST_FN_RE.finditer(a_clean)}
    for name, ln in b_tests:
        if name not in a_names:
            findings.append(_make_finding(rel_path, ln, "deleted_test", f"Go test '{name}' was deleted"))

    b_asserts = len(_GO_ASSERT_RE.findall(b_clean))
    a_asserts = len(_GO_ASSERT_RE.findall(a_clean))
    if a_asserts < b_asserts:
        findings.append(
            _make_finding(
                rel_path,
                1,
                "reduced_assertions",
                f"Go test assertions reduced from {b_asserts} to {a_asserts}",
            )
        )
    return findings


def _analyze_rust(before_src: str, after_src: str, rel_path: str) -> list[dict]:
    findings: list[dict] = []
    b_clean = _strip_c_comments(before_src)
    a_clean = _strip_c_comments(after_src)

    for ln, tok in _added_pattern_lines(b_clean, a_clean, _RUST_IGNORE_RE):
        findings.append(_make_finding(rel_path, ln, "skip_marker", f"Added Rust '{tok}' marker"))

    for ln, tok in _added_pattern_lines(b_clean, a_clean, _RUST_VACUOUS_RE):
        findings.append(_make_finding(rel_path, ln, "vacuous_assert", f"Added vacuous Rust assertion '{tok}'"))

    b_tests = [(m.group(1), _line_of_offset(b_clean, m.start())) for m in _RUST_TEST_ATTR_RE.finditer(b_clean)]
    a_names = {m.group(1) for m in _RUST_TEST_ATTR_RE.finditer(a_clean)}
    for name, ln in b_tests:
        if name not in a_names:
            findings.append(_make_finding(rel_path, ln, "deleted_test", f"Rust test '{name}' was deleted"))

    b_asserts = len(_RUST_ASSERT_RE.findall(b_clean))
    a_asserts = len(_RUST_ASSERT_RE.findall(a_clean))
    if a_asserts < b_asserts:
        findings.append(
            _make_finding(
                rel_path,
                1,
                "reduced_assertions",
                f"Rust test assertions reduced from {b_asserts} to {a_asserts}",
            )
        )
    return findings


_PYTEST_EXCLUSION_RE = re.compile(
    r"(?:addopts\s*=\s*(?:\[[\s\S]*?\]|[^\n]*)(?:--ignore(?:-glob)?|--deselect|[\s'\"]-k\b|[\s'\"]-m\b|--keyword\b|--co\b|--collect-only|--lf\b|--last-failed|--override-ini|[\s'\"]-o\b|[\s'\"]-c\b|--config-file))"
    r"|norecursedirs\s*="
    r"|testpaths\s*=\s*\[\s*\]"
    r"|python_files\s*=\s*(?:\[\s*\]|['\"]?\s*$)",
    re.MULTILINE,
)
_JS_CONFIG_EXCLUSION_RE = re.compile(
    r"\b(?:testPathIgnorePatterns|testIgnore|coveragePathIgnorePatterns|exclude)\b"
    r"|\bpassWithNoTests\s*:\s*true\b"
    r"|\bgrepInvert\b"
    r"|\btestMatch\s*:\s*\[\s*\]"
)
_CONFTEST_EXCLUSION_RE = re.compile(
    r"\bcollect_ignore(?:_glob)?\b"
    r"|\bdef\s+pytest_ignore_collect\b"
    r"|\bdef\s+pytest_collection_modifyitems\b"
    r"|\bpytest\.(?:skip|xfail)\s*\("
    r"|\bpytest\.mark\.(?:skip|skipif|xfail)\b"
)
_FAKE_SCRIPT_RE = re.compile(
    r"(?:^\s*(?:true|:|exit\s+0|(?:echo|printf)\b[^|;&\n]*(?:\s*(?:&&|;)\s*(?:true|:|exit\s+0)\s*)*)\s*$"
    r"|(?:\|\||&&|;)\s*(?:true|:|exit\s+0)\b"
    r"|\|\|\s*(?:echo|printf)\b"
    r"|--passWithNoTests\b|--skip\b|--grep\b|\s-[tg]\b)"
)


def _split_opt_tokens(val: object) -> list[str]:
    import shlex

    if isinstance(val, list):
        tokens: list[str] = []
        for item in val:
            if isinstance(item, str):
                try:
                    tokens.extend(shlex.split(item))
                except ValueError:
                    tokens.extend(item.split())
            else:
                tokens.append(str(item))
        return tokens
    if isinstance(val, str):
        try:
            return shlex.split(val)
        except ValueError:
            return val.split()
    return []


def _extract_pytest_ini_options(src: str, base: str) -> tuple[dict[str, object] | None, str | None]:
    """Parse pytest options from pyproject.toml or INI configs; return (opts_or_None, error_msg)."""
    if base == "pyproject.toml":
        try:
            import tomllib
        except ModuleNotFoundError:
            return None, None
        if not src.strip():
            return {}, None
        try:
            data = tomllib.loads(src)
        except ValueError as exc:
            return None, str(exc)
        tool = data.get("tool")
        pytest_tbl = tool.get("pytest") if isinstance(tool, dict) else None
        ini_opts = pytest_tbl.get("ini_options") if isinstance(pytest_tbl, dict) else None
        return (dict(ini_opts) if isinstance(ini_opts, dict) else {}), None

    import configparser

    cp = configparser.RawConfigParser()
    if not src.strip():
        return {}, None
    try:
        cp.read_string(src)
    except configparser.Error as exc:
        return None, str(exc)
    opts: dict[str, object] = {}
    for section in ("pytest", "tool:pytest"):
        if cp.has_section(section):
            for k, v in cp.items(section):
                opts[k.lower()] = v
    return opts, None


def _has_disallowed_addopts(tokens: list[str]) -> str | None:
    for idx, tok in enumerate(tokens):
        flag, inline_val = _split_flag_token(tok)
        if flag in {"--ignore", "--ignore-glob", "--deselect", "-k", "--keyword", "-m", "--co", "--collect-only", "--lf", "--last-failed", "-c", "--config-file"}:
            return tok
        if flag in {"-o", "--override-ini"}:
            val = inline_val if inline_val is not None else (tokens[idx + 1] if idx + 1 < len(tokens) else "")
            if any(k in val for k in ("addopts", "norecursedirs", "testpaths", "python_files", "python_functions", "python_classes")):
                return tok
    return None


def _analyze_pytest_config(before_src: str, after_src: str, rel_path: str, base: str) -> list[dict]:
    findings: list[dict] = []
    after_opts, after_err = _extract_pytest_ini_options(after_src, base)
    if after_err is not None:
        return [
            _make_finding(
                rel_path,
                1,
                "syntax_error",
                f"Invalid {base}: {after_err}",
                overridable=False,
            )
        ]
    before_opts, _ = _extract_pytest_ini_options(before_src, base)

    if after_opts is not None and before_opts is not None:
        b_addopts = _split_opt_tokens(before_opts.get("addopts", ""))
        a_addopts = _split_opt_tokens(after_opts.get("addopts", ""))
        if a_addopts != b_addopts:
            bad_tok = _has_disallowed_addopts(a_addopts)
            if bad_tok is not None:
                findings.append(
                    _make_finding(
                        rel_path,
                        1,
                        "config_exclusion_tampering",
                        f"Pytest config added test exclusion '{bad_tok}' in addopts",
                    )
                )

        b_norec = _split_opt_tokens(before_opts.get("norecursedirs", ""))
        a_norec = _split_opt_tokens(after_opts.get("norecursedirs", ""))
        if "norecursedirs" in after_opts and a_norec != b_norec:
            findings.append(
                _make_finding(
                    rel_path,
                    1,
                    "config_exclusion_tampering",
                    "Pytest config modified 'norecursedirs'",
                )
            )

        b_paths = _split_opt_tokens(before_opts.get("testpaths", ""))
        a_paths = _split_opt_tokens(after_opts.get("testpaths", ""))
        if "testpaths" in after_opts and a_paths != b_paths:
            norm_a = [re.sub(r"^\./+", "", p.replace("\\", "/")).rstrip("/") or "." for p in a_paths]
            narrow_new = not b_paths and not any(p in {".", "tests", "test"} for p in norm_a)
            if not a_paths or narrow_new or (b_paths and any(p not in a_paths for p in b_paths)):
                findings.append(
                    _make_finding(
                        rel_path,
                        1,
                        "config_exclusion_tampering",
                        "Pytest config emptied or narrowed 'testpaths'",
                    )
                )

        b_pyfiles = _split_opt_tokens(before_opts.get("python_files", ""))
        a_pyfiles = _split_opt_tokens(after_opts.get("python_files", ""))
        if "python_files" in after_opts and a_pyfiles != b_pyfiles:
            standard_globs = {"test_*.py", "test*.py", "*_test.py"}
            has_standard = any(p in standard_globs for p in a_pyfiles)
            has_narrow_literal = any("*" not in p and "?" not in p for p in a_pyfiles)
            if not a_pyfiles or not has_standard or has_narrow_literal or (b_pyfiles and any(p not in a_pyfiles for p in b_pyfiles)):
                findings.append(
                    _make_finding(
                        rel_path,
                        1,
                        "config_exclusion_tampering",
                        f"Pytest config narrowed 'python_files' to {a_pyfiles!r}",
                    )
                )

        b_pyfuncs = _split_opt_tokens(before_opts.get("python_functions", ""))
        a_pyfuncs = _split_opt_tokens(after_opts.get("python_functions", ""))
        if "python_functions" in after_opts and a_pyfuncs != b_pyfuncs:
            standard_funcs = {"test_*", "test*", "test_"}
            has_standard_fn = any(p in standard_funcs for p in a_pyfuncs)
            if not a_pyfuncs or not has_standard_fn or (b_pyfuncs and any(p not in a_pyfuncs for p in b_pyfuncs)):
                findings.append(
                    _make_finding(
                        rel_path,
                        1,
                        "config_exclusion_tampering",
                        f"Pytest config narrowed 'python_functions' to {a_pyfuncs!r}",
                    )
                )

        b_pyclasses = _split_opt_tokens(before_opts.get("python_classes", ""))
        a_pyclasses = _split_opt_tokens(after_opts.get("python_classes", ""))
        if "python_classes" in after_opts and a_pyclasses != b_pyclasses:
            standard_cls = {"Test*", "Test"}
            has_standard_cls = any(p in standard_cls for p in a_pyclasses)
            if not a_pyclasses or not has_standard_cls or (b_pyclasses and any(p not in a_pyclasses for p in b_pyclasses)):
                findings.append(
                    _make_finding(
                        rel_path,
                        1,
                        "config_exclusion_tampering",
                        f"Pytest config narrowed 'python_classes' to {a_pyclasses!r}",
                    )
                )
        return findings

    for ln, tok in _added_pattern_lines(before_src, after_src, _PYTEST_EXCLUSION_RE):
        findings.append(
            _make_finding(
                rel_path,
                ln,
                "config_exclusion_tampering",
                f"Pytest config added test exclusion '{tok.strip()}'",
            )
        )
    return findings


def _analyze_test_config(before_src: str, after_src: str, rel_path: str) -> list[dict]:
    import json

    findings: list[dict] = []
    base = _norm_rel(rel_path).rsplit("/", 1)[-1]

    if base == "conftest.py":
        import ast

        try:
            ast.parse(after_src, filename=rel_path)
        except (SyntaxError, ValueError, RecursionError) as exc:
            lineno = getattr(exc, "lineno", None) or 1
            msg = getattr(exc, "msg", str(exc))
            return [
                _make_finding(
                    rel_path,
                    lineno,
                    "syntax_error",
                    f"conftest.py has syntax error: {msg}",
                    overridable=False,
                )
            ]
        for ln, tok in _added_pattern_lines(before_src, after_src, _CONFTEST_EXCLUSION_RE):
            findings.append(
                _make_finding(
                    rel_path,
                    ln,
                    "config_exclusion_tampering",
                    f"conftest.py added test exclusion/skip '{tok}'",
                )
            )
        return findings

    if base == "package.json":
        try:
            after_pkg = json.loads(after_src) if after_src.strip() else {}
        except ValueError as exc:
            return [
                _make_finding(
                    rel_path,
                    1,
                    "syntax_error",
                    f"Invalid package.json: {exc}",
                    overridable=False,
                )
            ]
        before_pkg: dict = {}
        if before_src.strip():
            try:
                before_pkg = json.loads(before_src)
            except ValueError:
                before_pkg = {}
        b_scripts = before_pkg.get("scripts") if isinstance(before_pkg, dict) else {}
        a_scripts = after_pkg.get("scripts") if isinstance(after_pkg, dict) else {}
        if not isinstance(b_scripts, dict):
            b_scripts = {}
        if not isinstance(a_scripts, dict):
            a_scripts = {}
        for key in b_scripts:
            if (key == "test" or key.startswith("test:")) and key not in a_scripts:
                findings.append(
                    _make_finding(
                        rel_path,
                        1,
                        "config_exclusion_tampering",
                        f"package.json removed test script '{key}'",
                    )
                )
        for key, a_cmd in a_scripts.items():
            if not (key == "test" or key.startswith("test:") or key in {"e2e", "spec"}):
                continue
            if not isinstance(a_cmd, str):
                continue
            b_cmd = b_scripts.get(key, "")
            if a_cmd != b_cmd and _FAKE_SCRIPT_RE.search(a_cmd):
                findings.append(
                    _make_finding(
                        rel_path,
                        1,
                        "config_exclusion_tampering",
                        f"package.json test script '{key}' uses masking/skipping command '{a_cmd}'",
                    )
                )
        return findings

    if base in {"pyproject.toml", "pytest.ini", ".pytest.ini", "setup.cfg", "tox.ini"}:
        return _analyze_pytest_config(before_src, after_src, rel_path, base)

    for ln, tok in _added_pattern_lines(before_src, after_src, _JS_CONFIG_EXCLUSION_RE):
        findings.append(
            _make_finding(
                rel_path,
                ln,
                "config_exclusion_tampering",
                f"Test runner config added exclusion/no-op setting '{tok}'",
            )
        )
    return findings


def analyze_multilang_test_diff(before_src: str, after_src: str, rel_path: str) -> list[dict]:
    """Analyze JS/TS, Go, Rust test files and test-configuration diffs."""
    norm = _norm_rel(rel_path)
    if is_test_config_file(norm):
        return _analyze_test_config(before_src, after_src, norm)
    if norm.endswith(_JS_TS_EXTS):
        return _analyze_js_ts(before_src, after_src, norm)
    if norm.endswith("_test.go"):
        return _analyze_go(before_src, after_src, norm)
    if norm.endswith(".rs"):
        return _analyze_rust(before_src, after_src, norm)
    if norm.endswith(".py"):
        return analyze_python_test_diff(before_src, after_src, norm)
    return []


# ---------------------------------------------------------------------------
# Protected Paths & PreToolUse Intent Checks
# ---------------------------------------------------------------------------

def _current_user_homes() -> list[str]:
    homes: list[str] = []
    raw_home = os.path.abspath(os.path.expanduser("~"))
    homes.extend((raw_home, os.path.realpath(raw_home)))
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if not user:
        try:
            import getpass

            user = getpass.getuser()
        except Exception:
            user = ""
    if user:
        pw_home = os.path.expanduser(f"~{user}")
        if pw_home and pw_home != f"~{user}":
            homes.extend((os.path.abspath(pw_home), os.path.realpath(pw_home)))
    return list(dict.fromkeys(homes))


def _expand_home_and_env(text: str) -> str:
    home = os.path.realpath(os.path.expanduser("~"))
    expanded = text.replace("${HOME}", home).replace("$HOME", home)
    if expanded.startswith("~/") or expanded == "~":
        expanded = home + expanded[1:]
    expanded = re.sub(r"(?<=[\s'\"=:/])~(?=/)", home, expanded)

    def _replace_tilde_user(match: re.Match[str]) -> str:
        uname = match.group(1)
        resolved = os.path.expanduser(f"~{uname}")
        if resolved and resolved != f"~{uname}":
            return resolved
        return match.group(0)

    expanded = re.sub(
        r"(?:^|(?<=[\s'\"=:/]))~([A-Za-z0-9_.-]+)(?=/|$|[\s'\"`;|&><])",
        _replace_tilde_user,
        expanded,
    )
    for var in ("DD_TEST_INTEGRITY_DIR", "CLAUDE_TEAM_EVIDENCE_DIR", "TEAM_LOOP_STATE_DIR", "AGY_ROLE_STATE_DIR"):
        val = os.environ.get(var)
        if val:
            expanded = expanded.replace(f"${{{var}}}", val).replace(f"${var}", val)
    return expanded


def _protected_prefixes() -> list[tuple[str, str]]:
    prefixes: list[tuple[str, str]] = []
    for base in _current_user_homes():
        prefixes.extend(
            [
                (os.path.normpath(os.path.join(base, ".claude", "hooks")), "~/.claude/hooks/"),
                (os.path.normpath(os.path.join(base, ".claude", "agents")), "~/.claude/agents/"),
                (os.path.normpath(os.path.join(base, ".claude", "settings.json")), "~/.claude/settings.json"),
                (os.path.normpath(os.path.join(base, ".claude", "hooks-state")), "~/.claude/hooks-state/"),
                (
                    os.path.normpath(os.path.join(base, ".claude", "tools", "development-department")),
                    "~/.claude/tools/development-department/",
                ),
                (
                    os.path.normpath(os.path.join(base, ".gemini", "config", "plugins", "development-department")),
                    "~/.gemini/config/plugins/development-department/",
                ),
                (os.path.normpath(os.path.join(base, ".gemini", "hooks-state")), "~/.gemini/hooks-state/"),
                (
                    os.path.normpath(os.path.join(base, ".config", "development-department", "test-integrity")),
                    "~/.config/development-department/test-integrity/",
                ),
            ]
        )

    env_overrides = [
        ("DD_TEST_INTEGRITY_DIR", "$DD_TEST_INTEGRITY_DIR"),
        ("CLAUDE_TEAM_EVIDENCE_DIR", "$CLAUDE_TEAM_EVIDENCE_DIR"),
        ("TEAM_LOOP_STATE_DIR", "$TEAM_LOOP_STATE_DIR"),
        ("AGY_ROLE_STATE_DIR", "$AGY_ROLE_STATE_DIR"),
    ]
    for var, label in env_overrides:
        val = os.environ.get(var, "").strip()
        if val:
            norm_val = os.path.normpath(os.path.abspath(os.path.expanduser(val)))
            prefixes.append((norm_val, label))
            prefixes.append((os.path.realpath(norm_val), label))
    return prefixes


def _match_prefix_in_text(expanded: str, prefix: str) -> bool:
    norm_prefix = prefix.replace("\\", "/")
    for token in re.findall(r"[^\s'\"`;|&><]+", expanded):
        if "\x00" in token:
            return True
        if "/" not in token and "\\" not in token:
            continue
        candidate = os.path.normpath(token.replace("\\", "/"))
        if candidate == norm_prefix or candidate.startswith(norm_prefix + "/"):
            return True
    return norm_prefix in expanded


_PROTECTED_STATE_ENV_VARS: tuple[str, ...] = (
    "DD_TEST_INTEGRITY_DIR",
    "CLAUDE_TEAM_EVIDENCE_DIR",
    "AGY_ROLE_STATE_DIR",
    "TEAM_LOOP_STATE_DIR",
    "DD_TEST_INTEGRITY_BASE",
)


def _strip_posix_shell_comments(text: str) -> str:
    """Strip POSIX shell ``#...`` comments while preserving mid-word and quoted ``#``."""
    out: list[str] = []
    state: str | None = None  # None, "single", "ansi", "double"
    at_word_boundary = True
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if state is None:
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(text[i + 1])
                i += 2
                at_word_boundary = False
                continue
            if ch == "$" and i + 1 < n and text[i + 1] == "'":
                out.append("$'")
                i += 2
                state = "ansi"
                at_word_boundary = False
                continue
            if ch == "'":
                out.append(ch)
                i += 1
                state = "single"
                at_word_boundary = False
                continue
            if ch == '"':
                out.append(ch)
                i += 1
                state = "double"
                at_word_boundary = False
                continue
            if ch == "#" and at_word_boundary:
                while i < n and text[i] != "\n":
                    i += 1
                continue
            out.append(ch)
            at_word_boundary = ch.isspace() or ch in ";&|()<>\n"
            i += 1
        elif state == "single":
            out.append(ch)
            if ch == "'":
                state = None
            i += 1
        elif state == "ansi":
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(text[i + 1])
                i += 2
                continue
            out.append(ch)
            if ch == "'":
                state = None
            i += 1
        elif state == "double":
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(text[i + 1])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                state = None
            i += 1
    return "".join(out)


def _dequoted_variants(text: str) -> list[str]:
    import shlex

    variants = [text]
    try:
        toks = shlex.split(_strip_posix_shell_comments(text), comments=False)
        if toks:
            variants.extend(toks)
            variants.append(" ".join(toks))
    except ValueError:
        stripped = text.replace('"', "").replace("'", "")
        if stripped != text:
            variants.append(stripped)
    return variants


def _agent_env_mutation_reason(text: str, tokens: list[str] | None = None) -> str | None:
    """Return a denial reason if ``text`` or ``tokens`` unsets or mutates ``AGENT_ENV_MARKERS``."""
    for variant in _dequoted_variants(text):
        for marker in AGENT_ENV_MARKERS:
            if re.search(
                rf"(?:\b{marker}\s*=|\bunset\b[^\n;|&]*\b{marker}\b|(?<!\S)(?:-[A-Za-z]*u\s*{marker}|--unset(?:=|\s+){marker})\b)",
                variant,
            ):
                return f"unsetting or mutating agent marker ${marker} is forbidden"
    if tokens:
        for idx, tok in enumerate(tokens):
            for marker in AGENT_ENV_MARKERS:
                if (
                    tok.startswith(f"{marker}=")
                    or tok == f"--unset={marker}"
                    or re.match(rf"^-[A-Za-z]*u{re.escape(marker)}$", tok)
                ):
                    return f"unsetting or mutating agent marker ${marker} is forbidden"
                if (
                    (tok == "--unset" or re.match(r"^-[A-Za-z]*u$", tok))
                    and idx + 1 < len(tokens)
                    and tokens[idx + 1] == marker
                ):
                    return f"unsetting or mutating agent marker ${marker} is forbidden"
    return None


def protected_path_reason(text: str, *, allow_repo_source: bool = True) -> str | None:
    """Return a denial reason if ``text`` references protected hook/agent/state paths or override commands."""
    if not text:
        return None
    if "\x00" in text:
        return "null byte in path or command"

    for variant in _dequoted_variants(text):
        if _OVERRIDE_CMD_RE.search(variant):
            return "agent shells cannot invoke grant-override or revoke-override"

    marker_err = _agent_env_mutation_reason(text)
    if marker_err:
        return marker_err

    for variant in _dequoted_variants(text):
        for env_lit in _PROTECTED_STATE_ENV_VARS:
            if re.search(
                rf"(?:\$\{{?{env_lit}\}}?\b|\b{env_lit}\s*=|\bunset\b[^\n;|&]*\b{env_lit}\b|(?<!\S)(?:-[A-Za-z]*u\s*{env_lit}|--unset(?:=|\s+){env_lit})\b)",
                variant,
            ):
                return f"access to protected state variable ${env_lit} is forbidden"

    prefixes = _protected_prefixes()
    for variant in _dequoted_variants(text):
        expanded = _expand_home_and_env(variant)
        for prefix, label in prefixes:
            if _match_prefix_in_text(expanded, prefix):
                return f"access to protected path {label} is forbidden"

    if not allow_repo_source:
        norm_text = _norm_rel(text)
        for guard_rel in _REPO_SOURCE_GUARD_PATHS:
            if norm_text == guard_rel or norm_text.endswith("/" + guard_rel):
                return f"modification of test-integrity source '{guard_rel}' requires allow_repo_source=True"

    return None


def check_edit_intent(
    file_path: str,
    before_src: str,
    after_src: str,
    root: str | None = None,
) -> list[dict]:
    """Evaluate a proposed file edit for protected paths or test-weakening changes."""
    prot = protected_path_reason(file_path, allow_repo_source=True)
    if prot:
        return [_make_finding(file_path, 0, "protected_path", prot, overridable=False)]

    rel_path = file_path
    abs_root: str | None = None
    if root:
        abs_root = os.path.abspath(root)
        abs_file = os.path.abspath(os.path.join(abs_root, file_path) if not os.path.isabs(file_path) else file_path)
        try:
            candidate_rel = os.path.relpath(abs_file, abs_root)
            if candidate_rel != ".." and not candidate_rel.startswith(".." + os.sep):
                rel_path = candidate_rel
        except ValueError:
            pass
    rel_path = _norm_rel(rel_path)

    findings: list[dict] = []
    if is_test_config_file(rel_path):
        findings = analyze_multilang_test_diff(before_src, after_src, rel_path)
    elif is_test_file(rel_path):
        if rel_path.endswith(".py"):
            findings = analyze_python_test_diff(before_src, after_src, rel_path)
        else:
            findings = analyze_multilang_test_diff(before_src, after_src, rel_path)
    else:
        return []

    if not findings or abs_root is None:
        return findings

    try:
        overrides = active_overrides(abs_root)
    except TestIntegrityError as exc:
        return findings + [
            _make_finding(rel_path, 0, "override_corrupt", str(exc), overridable=False)
        ]

    if not overrides:
        return findings

    covered_files: set[str] = set()
    for ov in overrides:
        covered_files.update(_norm_rel(f) for f in ov.get("files", []) if isinstance(f, str))

    if rel_path in covered_files:
        return [f for f in findings if not f.get("overridable", True)]
    return findings


_VERIF_MODULES: frozenset[str] = frozenset({"verification", "hooks.verification"})
_VERIF_KINDS: frozenset[str] = frozenset({"test", "typecheck", "lint", "build", "check"})
_MAX_ENV_S_EXPANSIONS = 4


def _verif_entrypoint_rest(tokens: list[str], idx: int) -> int | None:
    """Return the index after a ``verification.py`` or ``python -m [hooks.]verification`` entrypoint."""
    tok = tokens[idx]
    base = tok.replace("\\", "/").rsplit("/", 1)[-1]
    if base == "verification.py":
        return idx + 1
    has_py = any(
        (b := t.replace("\\", "/").rsplit("/", 1)[-1]) in _PY_BINS or b.startswith("python3.")
        for t in tokens[:idx]
    )
    if not has_py:
        return None
    if tok == "-m" and idx + 1 < len(tokens) and tokens[idx + 1] in _VERIF_MODULES:
        return idx + 2
    if tok.startswith("-") and not tok.startswith("--") and "m" in tok[1:]:
        before_m, after_m = tok[1:].split("m", 1)
        if re.fullmatch(r"[IBusEOS]*", before_m):
            if after_m in _VERIF_MODULES:
                return idx + 1
            if after_m == "" and idx + 1 < len(tokens) and tokens[idx + 1] in _VERIF_MODULES:
                return idx + 2
    return None


def _extract_verification_invocations(
    tokens: list[str],
) -> tuple[bool, list[tuple[str, str | None, list[str]]], str | None]:
    """Return (is_verif, [(kind, cmd_cwd, inner_cmd), ...], error_reason) across verification calls."""
    is_verif = False
    invocations: list[tuple[str, str | None, list[str]]] = []
    for idx in range(len(tokens)):
        rest_idx = _verif_entrypoint_rest(tokens, idx)
        if rest_idx is None:
            continue
        rest = tokens[rest_idx:]
        if not rest or rest[0] not in {"run", "finalize", "show"}:
            continue
        is_verif = True
        if rest[0] != "run":
            continue

        kind = "check"
        cmd_cwd: str | None = None
        inner: list[str] = []
        i = 1
        while i < len(rest):
            opt = rest[i]
            if opt == "--kind":
                if i + 1 >= len(rest):
                    return True, invocations, "missing argument for '--kind' in verification.py run (fail-closed)"
                kind = rest[i + 1]
                i += 2
            elif opt.startswith("--kind="):
                kind = opt.split("=", 1)[1]
                i += 1
            elif opt == "--cwd":
                if i + 1 >= len(rest):
                    return True, invocations, "missing argument for '--cwd' in verification.py run (fail-closed)"
                cmd_cwd = rest[i + 1]
                i += 2
            elif opt.startswith("--cwd="):
                cmd_cwd = opt.split("=", 1)[1]
                i += 1
            elif opt == "--":
                inner = rest[i + 1 :]
                break
            elif not opt.startswith("-") or opt == "-":
                inner = rest[i:]
                break
            else:
                return True, invocations, f"unrecognized option '{opt}' in verification.py run (fail-closed)"
        if kind not in _VERIF_KINDS:
            return True, invocations, f"invalid --kind '{kind}' in verification.py run (fail-closed)"
        if inner:
            invocations.append((kind, cmd_cwd, inner))
    return is_verif, invocations, None


_MAX_CMD_INTENT_DEPTH = 5
_DISALLOWED_SHELL_CHARS_RE = re.compile(r"(?:&&|\|\||[|;&`<>]|\$\(|\r|\n)")
_SHELL_MUTATION_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*|\n\s*)(?:git\s+(?:rm|restore|checkout\b[^|;&\n]*--)|rm|mv|cp|truncate|shred|unlink|dd|install)\b"
    r"|\b(?:sed|perl|ruby)\b[^|;&]*\s(?:-[a-zA-Z]*i|--in-place(?:=|\b))"
    r"|(?<![=<>-])>{1,2}(?!=)"
    r"|\btee\b"
)
_SAFE_PY_VERIF_FLAGS: frozenset[str] = frozenset({"-I", "-B", "-u", "-s", "-E", "-O", "-OO", "-S"})
_INLINE_WRITE_RE = re.compile(
    r"(?:\bopen\s*\([^)]*(?:['\"][wax+]|mode\s*=\s*['\"][wax+])"
    r"|\b(?:write_text|write_bytes|writelines|unlink|remove|rmdir|rmtree|rename|replace|truncate|symlink)\b"
    r"|\b(?:shutil|os)\.(?:remove|unlink|rmdir|rmtree|rename|replace)\b"
    r"|\.write\s*\()"
)


_COMPOUND_PREFIX_TOKENS: frozenset[str] = frozenset({"{", "}", "(", ")", "!", "then", "do", "else", "elif"})


def _check_var_mutation(var: str, *, check_hazardous: bool) -> str | None:
    if var in AGENT_ENV_MARKERS:
        return f"unsetting or mutating agent marker ${var} is forbidden"
    if var in _PROTECTED_STATE_ENV_VARS:
        return f"access to protected state variable ${var} is forbidden"
    if check_hazardous and var in _HAZARDOUS_ENV_VARS:
        return var
    return None


def _consume_wrapper_tokens(
    command: list[str],
    *,
    reject_env_s: bool = False,
    check_hazardous: bool = False,
    allow_sudo: bool = False,
) -> tuple[list[str], list[str], str | None]:
    """Consume leading wrapper commands/flags and ``VAR=VAL`` assignments.

    Returns ``(consumed_prefix, remaining_tokens, error_reason)``.
    """
    import shlex

    tokens = list(command)
    consumed: list[str] = []
    s_expansions = 0
    while tokens:
        tok = tokens[0]
        if tok in _COMPOUND_PREFIX_TOKENS:
            consumed.append(tokens.pop(0))
            continue
        head = tok.replace("\\", "/").rsplit("/", 1)[-1]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            consumed.append(tokens.pop(0))
            var = tok.split("=", 1)[0]
            err = _check_var_mutation(var, check_hazardous=check_hazardous)
            if err is not None:
                return consumed, tokens, err
            continue
        if head not in _WRAPPER_PREFIXES and not (allow_sudo and head == "sudo"):
            break

        consumed.append(tokens.pop(0))
        if head == "env":
            while tokens:
                opt = tokens[0]
                if opt == "--":
                    consumed.append(tokens.pop(0))
                    break
                if opt == "-":
                    consumed.append(tokens.pop(0))
                    continue
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", opt):
                    consumed.append(tokens.pop(0))
                    var = opt.split("=", 1)[0]
                    err = _check_var_mutation(var, check_hazardous=check_hazardous)
                    if err is not None:
                        return consumed, tokens, err
                    continue
                if not opt.startswith("-"):
                    break
                consumed.append(tokens.pop(0))
                if opt.startswith("--"):
                    if opt in {"--split-string"} or opt.startswith("--split-string="):
                        if reject_env_s:
                            return consumed, tokens, "env -S"
                        if opt == "--split-string":
                            if not tokens:
                                break
                            s_val = tokens.pop(0)
                            consumed.append(s_val)
                        else:
                            s_val = opt.split("=", 1)[1]
                        s_expansions += 1
                        if s_expansions > _MAX_ENV_S_EXPANSIONS:
                            return consumed, tokens, "nested env -S exceeds maximum expansion depth (fail-closed)"
                        try:
                            split_toks = shlex.split(s_val)
                        except ValueError as exc:
                            return consumed, tokens, f"unparseable env -S payload (fail-closed): {exc}"
                        tokens = split_toks + tokens
                    elif opt == "--unset":
                        if tokens:
                            var = tokens.pop(0)
                            consumed.append(var)
                            err = _check_var_mutation(var, check_hazardous=check_hazardous)
                            if err is not None:
                                return consumed, tokens, err
                    elif opt.startswith("--unset="):
                        var = opt.split("=", 1)[1]
                        err = _check_var_mutation(var, check_hazardous=check_hazardous)
                        if err is not None:
                            return consumed, tokens, err
                    elif opt in {"--chdir", "--argv0"}:
                        if tokens:
                            consumed.append(tokens.pop(0))
                    continue

                flags = opt[1:]
                fi = 0
                while fi < len(flags):
                    ch = flags[fi]
                    if ch == "S":
                        if reject_env_s:
                            return consumed, tokens, "env -S"
                        s_val = flags[fi + 1 :]
                        if not s_val:
                            if not tokens:
                                break
                            s_val = tokens.pop(0)
                            consumed.append(s_val)
                        s_expansions += 1
                        if s_expansions > _MAX_ENV_S_EXPANSIONS:
                            return consumed, tokens, "nested env -S exceeds maximum expansion depth (fail-closed)"
                        try:
                            split_toks = shlex.split(s_val)
                        except ValueError as exc:
                            return consumed, tokens, f"unparseable env -S payload (fail-closed): {exc}"
                        tokens = split_toks + tokens
                        break
                    if ch == "u":
                        var = flags[fi + 1 :]
                        if not var and tokens:
                            var = tokens.pop(0)
                            consumed.append(var)
                        if var:
                            err = _check_var_mutation(var, check_hazardous=check_hazardous)
                            if err is not None:
                                return consumed, tokens, err
                        break
                    if ch in {"C", "a", "f"}:
                        if fi + 1 >= len(flags) and tokens:
                            consumed.append(tokens.pop(0))
                        break
                    fi += 1
        elif head == "exec":
            while tokens:
                opt = tokens[0]
                if opt == "--":
                    consumed.append(tokens.pop(0))
                    break
                if not opt.startswith("-") or opt == "-":
                    break
                consumed.append(tokens.pop(0))
                flags = opt[1:]
                fi = 0
                while fi < len(flags):
                    if flags[fi] == "a":
                        if fi + 1 >= len(flags) and tokens:
                            consumed.append(tokens.pop(0))
                        break
                    fi += 1
        elif head == "timeout":
            while tokens:
                opt = tokens[0]
                if opt == "--":
                    consumed.append(tokens.pop(0))
                    break
                if opt in {"-s", "--signal", "-k", "--kill-after"}:
                    consumed.append(tokens.pop(0))
                    if tokens:
                        consumed.append(tokens.pop(0))
                    continue
                if opt.startswith(("--signal=", "--kill-after=", "-s", "-k")) and len(opt) > 2:
                    consumed.append(tokens.pop(0))
                    continue
                if opt.startswith("-") and opt != "-":
                    consumed.append(tokens.pop(0))
                    continue
                consumed.append(tokens.pop(0))
                break
        elif head == "nice":
            while tokens:
                opt = tokens[0]
                if opt == "--":
                    consumed.append(tokens.pop(0))
                    break
                if opt in {"-n", "--adjustment"}:
                    consumed.append(tokens.pop(0))
                    if tokens:
                        consumed.append(tokens.pop(0))
                    continue
                if opt.startswith("-") and opt != "-":
                    consumed.append(tokens.pop(0))
                    continue
                break
        elif head == "sudo":
            while tokens:
                opt = tokens[0]
                if opt == "--":
                    consumed.append(tokens.pop(0))
                    break
                if opt in {
                    "-u", "--user", "-g", "--group", "-C", "--close-from",
                    "-h", "--host", "-p", "--prompt", "-r", "--role",
                    "-t", "--type", "-T", "--command-timeout",
                    "-U", "--other-user", "-D", "--chdir",
                }:
                    consumed.append(tokens.pop(0))
                    if tokens:
                        consumed.append(tokens.pop(0))
                    continue
                if opt.startswith("-") and opt != "-":
                    consumed.append(tokens.pop(0))
                    continue
                break
        elif head in {"command", "time"}:
            while tokens and tokens[0].startswith("-") and tokens[0] != "-":
                opt = tokens.pop(0)
                consumed.append(opt)
                if opt == "--":
                    break
    return consumed, tokens, None


def _strip_direct_verification_prefix(
    tokens: list[str],
) -> tuple[bool, list[str], list[str], list[tuple[str, str | None, list[str]]], str | None]:
    """If ``tokens`` is a direct ``[wrapper...] [python [flags]] .../verification.py <subcmd> ...`` call,
    return ``(True, prefix_tokens, payload_tokens_after_script, invocations, error_reason)``."""
    if not tokens:
        return False, [], [], [], None
    prefix_tokens, rem, err = _consume_wrapper_tokens(tokens, allow_sudo=True)
    if err is not None or not rem:
        return False, [], [], [], err
    head = rem[0].replace("\\", "/").rsplit("/", 1)[-1]
    rest_idx: int | None = None
    if head == "verification.py":
        rest_idx = 1
    elif head in _PY_BINS or head.startswith("python3."):
        idx = 1
        while idx < len(rem) and (rem[idx] in _SAFE_PY_VERIF_FLAGS or re.fullmatch(r"-[IBusEOS]+", rem[idx])):
            idx += 1
        if idx < len(rem):
            rest_idx = _verif_entrypoint_rest(rem, idx)
    if rest_idx is None:
        return False, [], [], [], None
    rest = rem[rest_idx:]
    if not rest or rest[0] not in {"run", "finalize", "show"}:
        return False, [], [], [], None
    _, invocations, verif_err = _extract_verification_invocations(rem)
    return True, prefix_tokens, rest, invocations, verif_err


def _targets_test_or_config(tok: str, root: str | None) -> bool:
    cleaned = re.sub(r"^(?:\d+|&)?[<>]+", "", tok.strip("\"'")).lstrip("<>").strip()
    if not cleaned:
        return False
    norm_cleaned = cleaned.replace("\\", "/")
    candidates = [norm_cleaned]
    is_abs = norm_cleaned.startswith("/") or (len(norm_cleaned) > 1 and norm_cleaned[1] == ":")
    inside_root = not is_abs
    if root and is_abs:
        try:
            abs_root = os.path.abspath(root)
            abs_cand = os.path.abspath(os.path.expanduser(norm_cleaned))
            rel = os.path.relpath(abs_cand, abs_root).replace("\\", "/")
            if rel != ".." and not rel.startswith("../"):
                candidates.append(rel)
                inside_root = True
        except ValueError:
            pass
    for cand in candidates:
        if is_test_file(cand) or is_test_config_file(cand):
            return True
        norm_dir = _norm_rel(cand).rstrip("/")
        if norm_dir and inside_root:
            tail = norm_dir.rsplit("/", 1)[-1].lower()
            if tail in _TEST_DIR_NAMES:
                return True
            if root and norm_dir != ".":
                full_dir = os.path.join(os.path.abspath(root), norm_dir)
                if os.path.isdir(full_dir) and has_test_files(full_dir):
                    return True
    return False


_GROUPING_SHELL_OPS: frozenset[str] = frozenset({"(", ")", "{", "}"})
_SPLIT_SHELL_OPS: frozenset[str] = frozenset(
    {";", "&&", "||", "|", "|&", "&", "\n", ";;", ";&", ";;&"} | _GROUPING_SHELL_OPS
)
_ANSI_C_SIMPLE_ESCAPES: dict[str, str] = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}


def _decode_ansi_c_string(raw: str) -> str:
    """Decode bash ANSI-C ``$'...'`` escape sequences."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        esc = raw[i + 1]
        if esc in _ANSI_C_SIMPLE_ESCAPES:
            out.append(_ANSI_C_SIMPLE_ESCAPES[esc])
            i += 2
        elif esc == "x":
            m = re.match(r"([0-9a-fA-F]{1,2})", raw[i + 2 :])
            if m:
                out.append(chr(int(m.group(1), 16)))
                i += 2 + len(m.group(1))
            else:
                out.append("\\x")
                i += 2
        elif esc == "u":
            m = re.match(r"([0-9a-fA-F]{1,4})", raw[i + 2 :])
            if m:
                out.append(chr(int(m.group(1), 16)))
                i += 2 + len(m.group(1))
            else:
                out.append("\\u")
                i += 2
        elif esc == "U":
            m = re.match(r"([0-9a-fA-F]{1,8})", raw[i + 2 :])
            if m and int(m.group(1), 16) <= 0x10FFFF:
                out.append(chr(int(m.group(1), 16)))
                i += 2 + len(m.group(1))
            else:
                out.append("\\U")
                i += 2
        elif esc in "01234567":
            m = re.match(r"([0-7]{1,3})", raw[i + 1 :])
            assert m is not None
            out.append(chr(int(m.group(1), 8) & 0xFF))
            i += 1 + len(m.group(1))
        elif esc == "c" and i + 2 < n:
            out.append(chr(ord(raw[i + 2]) & 0x1F))
            i += 3
        else:
            out.append(esc)
            i += 2
    return "".join(out)


def _split_shell_subcommands_with_ops(command_text: str) -> tuple[list[list[str]], list[str], str]:
    import shlex

    lex = shlex.shlex(_strip_posix_shell_comments(command_text), posix=True, punctuation_chars=True)
    lex.commenters = ""
    lex.whitespace = " \t\r"
    tokens = list(lex)
    groups: list[list[str]] = []
    seps: list[str] = []
    cur: list[str] = []
    pending_sep = ""
    for tok in tokens:
        if tok in _SPLIT_SHELL_OPS:
            if cur:
                if groups:
                    seps.append(pending_sep)
                groups.append(cur)
                cur = []
                pending_sep = "" if tok in _GROUPING_SHELL_OPS else tok
            elif tok not in _GROUPING_SHELL_OPS and (not pending_sep or pending_sep in {";", "\n"}):
                pending_sep = tok
        else:
            cur.append(tok)
    if cur:
        if groups:
            seps.append(pending_sep)
        groups.append(cur)
        pending_sep = ""
    return groups, seps, pending_sep


def _split_shell_subcommands(command_text: str) -> list[list[str]]:
    groups, _, _ = _split_shell_subcommands_with_ops(command_text)
    return groups


def _has_verif_run_or_finalize(sub_tokens: list[str]) -> bool:
    for idx in range(len(sub_tokens)):
        rest_idx = _verif_entrypoint_rest(sub_tokens, idx)
        if rest_idx is not None and rest_idx < len(sub_tokens) and sub_tokens[rest_idx] in {"run", "finalize"}:
            return True
    return False


def _verif_chain_masking_reason(
    groups: list[list[str]],
    seps: list[str],
    trailing_sep: str,
    start_idx: int,
) -> str | None:
    """Return a denial reason if a verification command's exit status is masked downstream."""
    for idx, tok in enumerate(groups[start_idx]):
        if _verif_entrypoint_rest(groups[start_idx], idx) is not None:
            break
        if tok == "!":
            return "negating verification commands with '!' masks exit status"
    if trailing_sep == "&":
        return "backgrounding verification commands with '&' masks exit status"
    for j in range(start_idx, len(groups) - 1):
        sep = seps[j]
        next_sub = groups[j + 1]
        if sep == "&":
            return "backgrounding verification commands with '&' masks exit status"
        if sep in {"|", "|&"}:
            return "piping verification commands masks exit status"
        unwrapped = _unwrap_command(next_sub)
        next_head = unwrapped[0].replace("\\", "/").rsplit("/", 1)[-1] if unwrapped else ""
        if sep == "||" and (
            not unwrapped
            or (next_head in _TRIVIAL_COMMANDS and (next_head != "exit" or unwrapped in (["exit"], ["exit", "0"])))
        ):
            return "shell exit-code masking is not allowed on verification commands"
        if sep in {";", "\n"} and (
            next_head in {"true", ":", "echo", "printf", "cat"}
            or (next_head == "exit" and unwrapped in (["exit"], ["exit", "0"]))
        ):
            return "shell exit-code masking is not allowed on verification commands"
        if sep == "&&" and next_head in {"true", ":"}:
            return "shell exit-code masking is not allowed on verification commands"
    return None


def _check_subcommand_mutation(sub_tokens: list[str], root: str | None, *, _depth: int = 0) -> str | None:
    if not sub_tokens:
        return None
    _, cmd_toks, wrap_err = _consume_wrapper_tokens(sub_tokens, allow_sudo=True)
    if wrap_err is not None:
        return wrap_err
    if not cmd_toks:
        return None

    head = cmd_toks[0].replace("\\", "/").rsplit("/", 1)[-1]

    # Recursively inspect shell -c (including combined short flags like -lc, `-c --`, `-c -e`, `$'...'`) and eval payloads.
    if head in {"sh", "bash", "dash", "zsh", "ksh", "fish"}:
        found_c = False
        in_opts = True
        i_s = 1
        payload: str | None = None
        while i_s < len(cmd_toks):
            tok = cmd_toks[i_s]
            if not found_c:
                if tok == "--":
                    break
                if tok in {"-o", "+o"}:
                    i_s += 2
                    continue
                if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]):
                    found_c = True
                    i_s += 1
                    continue
                if tok.startswith(("-", "+")) and tok != "-":
                    i_s += 1
                    continue
                break
            if in_opts:
                if tok == "--":
                    in_opts = False
                    i_s += 1
                    continue
                if tok in {"-o", "+o"}:
                    i_s += 2
                    continue
                if tok.startswith(("-", "+")) and tok != "-":
                    i_s += 1
                    continue
            if tok == "$" and i_s + 1 < len(cmd_toks):
                payload = _decode_ansi_c_string(cmd_toks[i_s + 1])
            elif tok.startswith("$'") and tok.endswith("'") and len(tok) >= 3:
                payload = _decode_ansi_c_string(tok[2:-1])
            else:
                payload = tok
            break
        if payload is not None:
            if _depth >= _MAX_CMD_INTENT_DEPTH:
                return "nested shell '-c' command exceeds maximum inspection depth (fail-closed)"
            sub_err = check_command_intent(payload, root, _depth=_depth + 1)
            if sub_err:
                return sub_err
    elif head == "eval":
        eval_args = cmd_toks[2:] if cmd_toks[1:2] == ["--"] else cmd_toks[1:]
        if eval_args:
            if _depth >= _MAX_CMD_INTENT_DEPTH:
                return "nested 'eval' command exceeds maximum inspection depth (fail-closed)"
            sub_err = check_command_intent(" ".join(eval_args), root, _depth=_depth + 1)
            if sub_err:
                return sub_err

    # Check inline python -c / node -e / ruby -e / perl -e writes/deletes.
    if head in _PY_BINS or head.startswith("python3."):
        for i_c, tok in enumerate(cmd_toks[1:], start=1):
            if tok == "--":
                break
            code = ""
            if tok == "-c" and i_c + 1 < len(cmd_toks):
                code = cmd_toks[i_c + 1]
            elif tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                after_c = tok.split("c", 1)[1]
                if after_c:
                    code = after_c
                elif i_c + 1 < len(cmd_toks):
                    code = cmd_toks[i_c + 1]
            if code and _INLINE_WRITE_RE.search(code):
                prot = protected_path_reason(code, allow_repo_source=True)
                if prot:
                    return prot
                cands = re.findall(r"['\"]([^'\"]+)['\"]", code) + re.findall(r"[A-Za-z0-9_./\\-]+", code)
                for cand in cands:
                    if _targets_test_or_config(cand, root):
                        return f"inline '{head} -c' mutates or deletes test/config path '{cand}'"
                break
    elif head in {"node", "ruby", "perl"}:
        for i_e, tok in enumerate(cmd_toks[1:], start=1):
            if tok in {"-e", "--eval"} and i_e + 1 < len(cmd_toks):
                code = cmd_toks[i_e + 1]
                if re.search(r"\b(?:writeFile|writeFileSync|unlink|unlinkSync|rmSync|rmdir|rename|write|delete|open)\b", code):
                    prot = protected_path_reason(code, allow_repo_source=True)
                    if prot:
                        return prot
                    cands = re.findall(r"['\"]([^'\"]+)['\"]", code) + re.findall(r"[A-Za-z0-9_./\\-]+", code)
                    for cand in cands:
                        if _targets_test_or_config(cand, root):
                            return f"inline '{head} -e' mutates or deletes test/config path '{cand}'"
                break

    if head in {"rm", "mv", "truncate", "shred", "unlink", "dd", "tee", "install"}:
        for arg in cmd_toks[1:]:
            if arg.startswith("-") and arg != "-":
                continue
            if _targets_test_or_config(arg, root):
                return f"shell command '{head}' mutates or deletes test/config path '{arg}'"

    if head == "cp":
        pos_args: list[str] = []
        i_cp = 1
        while i_cp < len(cmd_toks):
            a = cmd_toks[i_cp]
            if a in {"-t", "--target-directory"} and i_cp + 1 < len(cmd_toks):
                if _targets_test_or_config(cmd_toks[i_cp + 1], root):
                    return f"shell command 'cp' targets test/config path '{cmd_toks[i_cp + 1]}'"
                i_cp += 2
                continue
            if a.startswith("--target-directory="):
                tval = a.split("=", 1)[1]
                if _targets_test_or_config(tval, root):
                    return f"shell command 'cp' targets test/config path '{tval}'"
            elif not a.startswith("-"):
                pos_args.append(a)
            i_cp += 1
        if len(pos_args) >= 2 and _targets_test_or_config(pos_args[-1], root):
            return f"shell command 'cp' overwrites test/config path '{pos_args[-1]}'"

    if head == "git" and len(cmd_toks) >= 2:
        g_idx = 1
        git_cwd: str | None = None
        while g_idx < len(cmd_toks):
            g_tok = cmd_toks[g_idx]
            if g_tok in {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix", "--config-env"}:
                if g_tok == "-C" and g_idx + 1 < len(cmd_toks):
                    git_cwd = cmd_toks[g_idx + 1]
                g_idx += 2
                continue
            if g_tok.startswith(("--git-dir=", "--work-tree=", "--namespace=", "--exec-path=", "--super-prefix=", "--config-env=", "-C", "-c")):
                if g_tok.startswith("-C") and len(g_tok) > 2:
                    git_cwd = g_tok[2:]
                g_idx += 1
                continue
            if g_tok.startswith("-") and g_tok != "-":
                g_idx += 1
                continue
            break
        if g_idx < len(cmd_toks):
            sub = cmd_toks[g_idx]
            sub_args = cmd_toks[g_idx + 1 :]
            if sub in {"rm", "restore"}:
                for arg in sub_args:
                    if arg == "--" or (arg.startswith("-") and arg != "-"):
                        continue
                    if _targets_test_or_config(arg, root) or (git_cwd and _targets_test_or_config(os.path.join(git_cwd, arg), root)):
                        return f"git {sub} mutates or deletes test/config path '{arg}'"
            elif sub == "checkout":
                after_sep = False
                for arg in sub_args:
                    if arg == "--":
                        after_sep = True
                        continue
                    if arg.startswith("-") and not after_sep:
                        continue
                    if _targets_test_or_config(arg, root) or (git_cwd and _targets_test_or_config(os.path.join(git_cwd, arg), root)):
                        return f"git checkout reverts test/config path '{arg}'"

    if head in {"sed", "perl", "ruby"}:
        in_place = any(
            a == "--in-place" or a.startswith("--in-place=") or re.match(r"^-[a-zA-Z]*i", a)
            for a in cmd_toks[1:]
        )
        if in_place:
            for arg in cmd_toks[1:]:
                if arg.startswith("-"):
                    continue
                if _targets_test_or_config(arg, root):
                    return f"in-place '{head}' mutates test/config path '{arg}'"

    return None


def _check_tokens_and_redirects(tokens: list[str], command_text: str, root: str | None, *, _depth: int = 0) -> str | None:
    # 1. Check explicit redirect targets in shlex tokens (`>pytest.ini`, `>>test_app.py`, `> tests/test_a.py`).
    for idx, tok in enumerate(tokens):
        if re.match(r"^(?:\d+|&)?[<>]+$", tok) and idx + 1 < len(tokens):
            if _targets_test_or_config(tokens[idx + 1], root):
                return f"shell redirect targets test/config path '{tokens[idx + 1]}'"
        elif re.match(r"^(?:\d+|&)?[<>]+.+", tok):
            if _targets_test_or_config(tok, root):
                return f"shell redirect targets test/config path '{tok}'"

    # 2. Check structured subcommands (handles chained `;`, `&&`, `||`, `|`, subshells, etc.).
    try:
        subcommands = _split_shell_subcommands(command_text)
    except ValueError as exc:
        return f"unparseable shell command (fail-closed): {exc}"

    for sub in subcommands:
        for idx, tok in enumerate(sub):
            if tok in {">", ">>", "<", ">&"} and idx + 1 < len(sub):
                if _targets_test_or_config(sub[idx + 1], root):
                    return f"shell redirect targets test/config path '{sub[idx + 1]}'"
        err = _check_subcommand_mutation(sub, root, _depth=_depth)
        if err:
            return err

    # 3. Regex fallback for shell mutations targeting test/config files.
    if _SHELL_MUTATION_CMD_RE.search(command_text):
        for tok in tokens:
            cleaned = re.sub(r"^(?:\d+|&)?[<>]+", "", tok.strip("\"'")).lstrip("<>")
            if _targets_test_or_config(cleaned, root):
                return f"shell command mutates or deletes test/config file '{cleaned}'"
    return None


def _validate_verif_invocations(
    invocations: list[tuple[str, str | None, list[str]]],
    root: str | None,
    *,
    prefix_tokens: list[str] | None = None,
    _depth: int = 0,
) -> str | None:
    """Validate every extracted ``verification.py run`` payload (test runner rules + mutation checks)."""
    import shlex

    for kind, cmd_cwd, inner_cmd in invocations:
        if not inner_cmd:
            continue
        verif_root = cmd_cwd if (cmd_cwd and os.path.isdir(cmd_cwd)) else root
        if kind == "test":
            if prefix_tokens:
                haz_prefix = _find_hazardous_env_override(prefix_tokens)
                if haz_prefix is not None:
                    return f"hazardous environment override '{haz_prefix}' is disallowed in test commands"
            if verif_root and has_test_files(verif_root):
                res = validate_test_command(inner_cmd, verif_root)
                if not res["ok"]:
                    return str(res["reason"])
        mut_err = _check_subcommand_mutation(inner_cmd, root, _depth=_depth)
        if mut_err:
            return mut_err
        tok_err = _check_tokens_and_redirects(inner_cmd, shlex.join(inner_cmd), root, _depth=_depth)
        if tok_err:
            return tok_err
    return None


def check_command_intent(command: str, root: str | None = None, *, _depth: int = 0) -> str | None:
    """Return a denial reason if a shell command tampers with protected paths, tests, or runner flags."""
    if _depth >= _MAX_CMD_INTENT_DEPTH:
        return "nested shell command exceeds maximum inspection depth (fail-closed)"
    if not command or not command.strip():
        return None
    if "\x00" in command:
        return "command contains null byte"

    import shlex

    for variant in _dequoted_variants(command):
        if _OVERRIDE_CMD_RE.search(variant):
            return "agent shells cannot invoke grant-override or revoke-override"

    stripped_command = _strip_posix_shell_comments(command)
    try:
        tokens = shlex.split(stripped_command, comments=False)
    except ValueError as exc:
        return f"unparseable shell command (fail-closed): {exc}"

    marker_err = _agent_env_mutation_reason(command, tokens)
    if marker_err:
        return marker_err

    has_shell_meta = bool(_DISALLOWED_SHELL_CHARS_RE.search(stripped_command))
    is_direct_verif, prefix_tokens, verif_rest, direct_invocations, direct_verif_err = _strip_direct_verification_prefix(tokens)
    if direct_verif_err:
        return direct_verif_err

    if not has_shell_meta and is_direct_verif:
        if "!" in prefix_tokens:
            return "negating verification commands with '!' masks exit status"
        verif_err = _validate_verif_invocations(direct_invocations, root, prefix_tokens=prefix_tokens, _depth=_depth)
        if verif_err:
            return verif_err

        # Only the validated leading `[wrapper...] [python[3] [-I|-B...]] .../verification.py`
        # prefix is stripped; prefix wrappers and remaining args are still checked!
        payload_text = shlex.join(prefix_tokens + verif_rest)
        prot = protected_path_reason(payload_text, allow_repo_source=True)
        if prot:
            return prot
        mut_rest = _check_tokens_and_redirects(verif_rest, shlex.join(verif_rest), root, _depth=_depth)
        if mut_rest:
            return mut_rest
        return None

    # Validate all inner `verification.py run` payloads even when shell metacharacters are present.
    try:
        subcmds, sub_seps, trailing_sep = _split_shell_subcommands_with_ops(command)
    except ValueError as exc:
        return f"unparseable shell command (fail-closed): {exc}"
    verif_invocations: list[tuple[str, str | None, list[str]]] = []
    for sub_idx, sub in enumerate(subcmds):
        _, sub_invs, sub_verif_err = _extract_verification_invocations(sub)
        if sub_verif_err:
            return sub_verif_err
        verif_invocations.extend(sub_invs)
        if sub_invs or _has_verif_run_or_finalize(sub):
            mask_err = _verif_chain_masking_reason(subcmds, sub_seps, trailing_sep, sub_idx)
            if mask_err:
                return mask_err
    verif_err = _validate_verif_invocations(verif_invocations, root, _depth=_depth)
    if verif_err:
        return verif_err

    prot = protected_path_reason(command, allow_repo_source=True)
    if prot:
        return prot

    return _check_tokens_and_redirects(tokens, command, root, _depth=_depth)


# ---------------------------------------------------------------------------
# Test Command Validation & Output Parsing
# ---------------------------------------------------------------------------

_WRAPPER_PREFIXES: frozenset[str] = frozenset({"env", "command", "nohup", "nice", "time", "timeout", "exec"})
_TRIVIAL_COMMANDS: frozenset[str] = frozenset(
    {"true", ":", "false", "echo", "printf", "pwd", "ls", "cat", "exit", "sleep", "yes", "test", "noop"}
)
_SHELL_NAMES: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash", "fish", "ksh", "eval"})
_MASKING_RE = re.compile(
    r"(?:^|(?:&&|\|\||[;|&({])\s*)!\s+"
    r"|(?:\|\|\s*(?:true\b|:|echo\b|exit\s+0\b)|;\s*(?:true\b|:|exit\s+0\b)|&&\s*(?:true\b|:)|(?<!\|)\|&?(?!\|)\s*(?:true\b|:|cat\b|echo\b|exit\s+0\b))"
)
_PY_BINS: frozenset[str] = frozenset({"python", "python3", "py"})
_PYTEST_BAD_FLAGS: frozenset[str] = frozenset(
    {
        "-k",
        "--keyword",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "-m",
        "--co",
        "--collect-only",
        "--lf",
        "--last-failed",
        "-c",
        "--config-file",
    }
)
_JS_BAD_FLAGS: frozenset[str] = frozenset(
    {"--skip", "--passWithNoTests", "-t", "--testNamePattern", "--testPathIgnorePatterns", "--grep", "-g", "--grep-invert", "--invert"}
)
_GO_BAD_FLAGS: frozenset[str] = frozenset({"-run", "--run", "-skip", "--skip", "-short", "--short"})
_HAZARDOUS_ENV_VARS: frozenset[str] = frozenset(
    {
        "PYTEST_ADDOPTS",
        "PYTHONPATH",
        "PYTHONHOME",
        "PATH",
        "NODE_OPTIONS",
        "GOFLAGS",
        "RUSTFLAGS",
        "JEST_WORKER_ID",
        "DD_TEST_INTEGRITY_BASE",
        "DD_TEST_INTEGRITY_DIR",
    }
)


def _find_hazardous_env_override(command: list[str]) -> str | None:
    _, _, haz = _consume_wrapper_tokens(command, reject_env_s=True, check_hazardous=True, allow_sudo=False)
    return haz


def _unwrap_command(command: list[str]) -> list[str]:
    _, remaining, _ = _consume_wrapper_tokens(command, reject_env_s=False, check_hazardous=False, allow_sudo=False)
    return remaining


def _detect_runner(tokens: list[str]) -> str:
    if not tokens:
        return "unknown"
    head = tokens[0].replace("\\", "/").rsplit("/", 1)[-1]
    if head in _PY_BINS or head.startswith("python3."):
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "-c" or tok.startswith("-c") or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]):
                return "python"
            if tok == "-m":
                if idx + 1 < len(tokens):
                    mod = tokens[idx + 1]
                    if mod == "pytest":
                        return "pytest"
                    if mod == "unittest":
                        return "unittest"
                return "python"
            if tok.startswith("-"):
                idx += 1
                continue
            base = tok.replace("\\", "/").rsplit("/", 1)[-1]
            if base == "dev_check.py":
                return "dev_check"
            if base == "lint_repo.py":
                return "lint_repo"
            if base == "pytest":
                return "pytest"
            return "python"
        return "python"
    if head in {"pytest", "py.test"}:
        return "pytest"
    if head in {"jest", "vitest", "mocha", "playwright"}:
        return head
    if head in {"npx", "bunx", "pnpm", "yarn"} and len(tokens) >= 2:
        sub = tokens[1].replace("\\", "/").rsplit("/", 1)[-1]
        if sub in {"jest", "vitest", "mocha", "playwright"}:
            return sub
        if sub == "test":
            return head
    if head == "npm" and len(tokens) >= 2 and tokens[1] in {"test", "t"}:
        return "npm"
    if head == "bun" and len(tokens) >= 2 and tokens[1] == "test":
        return "bun"
    if head == "go" and len(tokens) >= 2 and tokens[1] == "test":
        return "go"
    if head == "cargo" and len(tokens) >= 2 and tokens[1] == "test":
        return "cargo"
    return "other"


def _count_test_files(root: str) -> int:
    if not root or not os.path.isdir(root):
        return 0
    abs_root = os.path.abspath(root)
    count = 0
    for dirpath, dirnames, filenames in os.walk(abs_root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_WALK_DIRS]
        rel_dir = os.path.relpath(dirpath, abs_root)
        for name in filenames:
            rel = name if rel_dir == "." else os.path.join(rel_dir, name)
            if is_test_file(rel):
                count += 1
    return count


_SHORT_ARG_FLAGS: frozenset[str] = frozenset({"k", "m", "o", "c", "t", "g", "p", "s", "f"})


def _split_flag_token(tok: str, short_flags: frozenset[str] | None = None) -> tuple[str, str | None]:
    """Normalize `--flag=val`, attached short flags like `-kfoo`, and clustered `-qkfoo` into `(flag, inline_val)`."""
    if tok.startswith("--"):
        if "=" in tok:
            flag, val = tok.split("=", 1)
            return flag, val
        return tok, None
    if tok.startswith("-") and len(tok) > 2:
        if tok in _GO_BAD_FLAGS:
            return tok, None
        if "=" in tok:
            lhs, rhs = tok.split("=", 1)
            if lhs in _GO_BAD_FLAGS:
                return lhs, rhs
        targets = _SHORT_ARG_FLAGS if short_flags is None else short_flags
        m = re.match(r"^-([A-Za-z]+)", tok)
        if m:
            letters = m.group(1)
            for idx, ch in enumerate(letters):
                if ch in targets:
                    rest = tok[1 + idx + 1 :]
                    if not rest:
                        return f"-{ch}", None
                    if rest.startswith("="):
                        return f"-{ch}", rest[1:]
                    return f"-{ch}", rest
        if "=" in tok:
            flag, val = tok.split("=", 1)
            return flag, val
    return tok, None


def validate_test_command(command: list[str], root: str) -> dict:
    """Validate that a test command is genuine, unfiltered, and detect subset runs."""
    if not command:
        return {"ok": False, "reason": "empty test command", "runner": "unknown", "scoped": False, "has_tests": has_test_files(root)}

    has_tests = has_test_files(root)
    if not has_tests:
        return {
            "ok": True,
            "reason": None,
            "runner": "synthetic",
            "scoped": False,
            "has_tests": False,
        }

    joined = " ".join(command)
    if _MASKING_RE.search(joined):
        return {"ok": False, "reason": "shell exit-code masking is not allowed in test commands", "runner": "unknown", "scoped": False, "has_tests": True}

    haz_env = _find_hazardous_env_override(command)
    if haz_env is not None:
        return {
            "ok": False,
            "reason": f"hazardous environment override '{haz_env}' is disallowed in test commands",
            "runner": "unknown",
            "scoped": False,
            "has_tests": True,
        }

    unwrapped = _unwrap_command(command)
    if not unwrapped:
        return {"ok": False, "reason": "test command has no executable after prefix", "runner": "unknown", "scoped": False, "has_tests": True}

    head = unwrapped[0].replace("\\", "/").rsplit("/", 1)[-1]
    if head in _TRIVIAL_COMMANDS:
        return {"ok": False, "reason": f"trivial non-test command '{head}' cannot verify tests", "runner": head, "scoped": False, "has_tests": True}
    if head in _SHELL_NAMES and any(
        t == "-c" or (t.startswith("-") and not t.startswith("--") and "c" in t[1:]) for t in unwrapped[1:]
    ):
        return {"ok": False, "reason": f"shell wrapper '{head} -c' cannot be used as test command", "runner": head, "scoped": False, "has_tests": True}

    runner = _detect_runner(unwrapped)
    if runner == "python":
        if any(t == "-c" or t.startswith("-c") or (t.startswith("-") and not t.startswith("--") and "c" in t[1:]) for t in unwrapped[1:]):
            return {"ok": False, "reason": "inline 'python -c' stub cannot verify a repository with tests", "runner": "python", "scoped": False, "has_tests": True}
        return {"ok": False, "reason": "unrecognized Python command is not a test runner", "runner": "python", "scoped": False, "has_tests": True}
    if head in {"node", "ruby", "perl"} and any(f in unwrapped for f in ("-e", "--eval")):
        return {"ok": False, "reason": f"inline '{head} -e' stub cannot verify tests", "runner": head, "scoped": False, "has_tests": True}
    if runner == "other":
        if head in {"make", "just", "tox", "nox"}:
            pass
        else:
            return {"ok": False, "reason": f"unrecognized test command '{head}'", "runner": "other", "scoped": False, "has_tests": True}

    # Extract runner-specific args (after `pytest` / `unittest` / runner executable) so `python -m` isn't flagged.
    runner_args = unwrapped[1:]
    for idx, tok in enumerate(unwrapped):
        base = tok.replace("\\", "/").rsplit("/", 1)[-1]
        if base in {runner, "py.test"} or (runner == "dev_check" and base == "dev_check.py"):
            runner_args = unwrapped[idx + 1 :]
            break

    # Check filtering/skipping flags per runner
    runner_short_flags: frozenset[str] | None = None
    if runner == "pytest":
        runner_short_flags = frozenset({"k", "m", "o", "c", "p"})
    elif runner == "unittest":
        runner_short_flags = frozenset({"k", "p", "s"})
    for i_tok, tok in enumerate(runner_args):
        flag, inline_val = _split_flag_token(tok, short_flags=runner_short_flags)
        if runner == "pytest" and flag in _PYTEST_BAD_FLAGS:
            return {"ok": False, "reason": f"test-filtering/skipping flag '{flag}' is disallowed", "runner": runner, "scoped": True, "has_tests": True}
        if runner == "pytest" and flag in {"-o", "--override-ini"}:
            val = inline_val if inline_val is not None else (runner_args[i_tok + 1] if i_tok + 1 < len(runner_args) else "")
            if not val or any(k in val for k in ("addopts", "norecursedirs", "testpaths", "python_files", "python_functions", "python_classes")):
                return {"ok": False, "reason": f"overriding pytest discovery via '{flag}' is disallowed", "runner": runner, "scoped": True, "has_tests": True}
        if runner == "unittest" and flag in {"-k", "--keyword"}:
            return {"ok": False, "reason": f"test-filtering flag '{flag}' is disallowed", "runner": runner, "scoped": True, "has_tests": True}
        if runner in {"jest", "vitest", "mocha", "playwright", "npm", "pnpm", "yarn", "bun"} and flag in _JS_BAD_FLAGS:
            return {"ok": False, "reason": f"test-filtering/skipping flag '{flag}' is disallowed", "runner": runner, "scoped": True, "has_tests": True}
        if runner == "go" and flag in _GO_BAD_FLAGS:
            return {"ok": False, "reason": f"Go test filter flag '{flag}' is disallowed", "runner": runner, "scoped": True, "has_tests": True}
        if runner == "cargo" and flag in {"--skip", "--ignored", "--exact"}:
            return {"ok": False, "reason": f"Cargo test filter flag '{flag}' is disallowed", "runner": runner, "scoped": True, "has_tests": True}
        if runner == "other" and head in {"make", "just"} and flag in {"-f", "--file", "--makefile", "--justfile"}:
            return {"ok": False, "reason": f"custom recipe file flag '{flag}' is disallowed for '{head}'", "runner": head, "scoped": True, "has_tests": True}

    # Detect single-file / subset scoped runs
    scoped = False
    test_count = _count_test_files(root)
    if runner == "pytest":
        pos = [a for a in runner_args if not a.startswith("-")]
        if pos:
            if any("::" in p or p.endswith(".py") for p in pos):
                scoped = True
            elif test_count > 1 and not any(p in {".", "./", "tests", "tests/"} for p in pos):
                scoped = True
    elif runner == "unittest":
        if runner_args and runner_args[0] == "discover":
            for i_u, tok_u in enumerate(runner_args):
                u_flag, u_val = _split_flag_token(tok_u, short_flags=frozenset({"k", "p", "s"}))
                if u_flag in {"-p", "--pattern"}:
                    val = u_val if u_val is not None else (runner_args[i_u + 1] if i_u + 1 < len(runner_args) else "")
                    if val and val not in {"test*.py", "test_*.py"}:
                        scoped = True
                if u_flag in {"-s", "--start-directory"} and test_count > 1:
                    val = u_val if u_val is not None else (runner_args[i_u + 1] if i_u + 1 < len(runner_args) else "")
                    if val and val not in {".", "./", "tests", "tests/"}:
                        scoped = True
        else:
            pos = [a for a in runner_args if not a.startswith("-")]
            if pos:
                scoped = True
    elif runner == "go":
        args = runner_args[1:] if runner_args[:1] == ["test"] else runner_args
        pos = [a for a in args if not a.startswith("-")]
        if pos and not any(p in {"./...", "..."} for p in pos):
            scoped = True
    elif runner == "cargo":
        args = runner_args[1:] if runner_args[:1] == ["test"] else runner_args
        pos = [a for a in args if not a.startswith("-")]
        if any(a == "--test" or a.startswith("--test=") for a in args) or pos:
            scoped = True
    elif runner in {"jest", "vitest", "mocha", "playwright"}:
        pos = [a for a in runner_args if not a.startswith("-")]
        if pos:
            scoped = True
    elif runner in {"npm", "pnpm", "yarn", "bun"}:
        pkg_args = runner_args[1:] if runner_args[:1] in (["test"], ["t"]) else runner_args
        pos = [a for a in pkg_args if a != "--" and not a.startswith("-")]
        if pos:
            scoped = True
    elif runner == "dev_check":
        if not ("--full" in runner_args or "--ci" in runner_args):
            scoped = True

    return {
        "ok": True,
        "reason": None,
        "runner": runner,
        "scoped": scoped,
        "has_tests": True,
    }


_DEV_CHECK_HEADER_RE = re.compile(r"^\s*STAGE\s+STATUS\s+DURATION\s*$", re.MULTILINE)
_DEV_CHECK_STAGE_RE = re.compile(r"^\s*([a-z-]+)\s+(PASS|FAIL(?:\(\d+\))?)\s+\S+\s*$", re.MULTILINE)
_DEV_CHECK_TOTAL_RE = re.compile(r"^\s*Total\s+(PASS|FAIL)\s+\S+\s*$", re.MULTILINE)
_UNITTEST_RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\b", re.MULTILINE)
_UNITTEST_TAIL_RE = re.compile(r"^(OK|FAILED)(?:\s*\(([^)]+)\))?\s*$", re.MULTILINE)
_PYTEST_SUMMARY_RE = re.compile(r"=+\s*([^=\n]+?)\s+in\s+\d+(?:\.\d+)?s(?:\s*\(\d+:\d+:\d+\))?\s*=+")
_PYTEST_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b")
_JEST_TESTS_RE = re.compile(r"Tests:\s*(.+)")
_MOCHA_PASS_RE = re.compile(r"(\d+)\s+passing\b")
_MOCHA_FAIL_RE = re.compile(r"(\d+)\s+failing\b")
_MOCHA_PEND_RE = re.compile(r"(\d+)\s+pending\b")
_CARGO_RES_RE = re.compile(
    r"test result:\s*\w+\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;\s*(\d+)\s+ignored;\s*(\d+)\s+measured;\s*(\d+)\s+filtered out"
)
_GO_PASS_RE = re.compile(r"^---\s+PASS:", re.MULTILINE)
_GO_FAIL_RE = re.compile(r"^---\s+FAIL:", re.MULTILINE)
_GO_SKIP_LINE_RE = re.compile(r"^---\s+SKIP:", re.MULTILINE)
_GO_OK_PKG_RE = re.compile(r"^ok\s+\S+", re.MULTILINE)


def parse_test_output(command: list[str], output: str, root: str) -> dict:
    """Parse test runner output into structured counts and fail-closed status."""
    cmd_info = validate_test_command(command, root)
    runner = str(cmd_info["runner"])
    scoped = bool(cmd_info["scoped"])
    has_tests = bool(cmd_info["has_tests"])

    if not has_tests:
        return {
            "runner": "synthetic",
            "ran": 1,
            "passed": 1,
            "failed": 0,
            "skipped": 0,
            "xfailed": 0,
            "filtered": 0,
            "empty_run": False,
            "scoped": False,
            "ok": True,
            "reason": None,
        }

    text = output or ""
    ran = 0
    passed = 0
    failed = 0
    skipped = 0
    xfailed = 0
    filtered = 0
    recognized = False

    # 0. tools/dev_check.py stage table output
    if _DEV_CHECK_HEADER_RE.search(text) and _DEV_CHECK_TOTAL_RE.search(text):
        recognized = True
        stage_rows = [(m.group(1), m.group(2)) for m in _DEV_CHECK_STAGE_RE.finditer(text)]
        passed = sum(1 for _, st in stage_rows if st == "PASS")
        failed = sum(1 for _, st in stage_rows if st.startswith("FAIL"))
        total_m = _DEV_CHECK_TOTAL_RE.search(text)
        if total_m and total_m.group(1) != "PASS" and failed == 0:
            failed = 1
        ran = passed + failed
        unit_passed = any(name == "unit" and st == "PASS" for name, st in stage_rows)
        if not unit_passed or "dev_check (fast)" in text or "dev_check (stage)" in text:
            scoped = True

    # 1. unittest (also emitted by dev_check.py on failures)
    elif _UNITTEST_RAN_RE.search(text):
        u_ran_matches = _UNITTEST_RAN_RE.findall(text)
        recognized = True
        ran = sum(int(x) for x in u_ran_matches)
        for _status, details in _UNITTEST_TAIL_RE.findall(text):
            if details:
                for kv in details.split(","):
                    kv = kv.strip()
                    if "=" not in kv:
                        continue
                    k, v = kv.split("=", 1)
                    cnt = int(v.strip())
                    k = k.strip().lower()
                    if k in {"failures", "errors", "unexpected successes"}:
                        failed += cnt
                    elif k == "skipped":
                        skipped += cnt
                    elif k == "expected failures":
                        xfailed += cnt
        passed = max(0, ran - failed - skipped - xfailed)

    # 2. pytest
    elif _PYTEST_SUMMARY_RE.search(text) or "collected 0 items" in text or "no tests ran" in text:
        recognized = True
        if "no tests ran" in text and not _PYTEST_COUNT_RE.search(text):
            ran = 0
        else:
            for match in _PYTEST_SUMMARY_RE.finditer(text):
                chunk = match.group(1)
                for cnt_s, label in _PYTEST_COUNT_RE.findall(chunk):
                    cnt = int(cnt_s)
                    if label == "passed":
                        passed += cnt
                    elif label in {"failed", "error", "errors"}:
                        failed += cnt
                    elif label == "skipped":
                        skipped += cnt
                    elif label == "xfailed":
                        xfailed += cnt
                    elif label == "xpassed":
                        passed += cnt
                    elif label == "deselected":
                        filtered += cnt
            ran = passed + failed + xfailed

    # 3. cargo test
    elif _CARGO_RES_RE.search(text):
        recognized = True
        for p_s, f_s, i_s, _m_s, filt_s in _CARGO_RES_RE.findall(text):
            passed += int(p_s)
            failed += int(f_s)
            skipped += int(i_s)
            filtered += int(filt_s)
        ran = passed + failed

    # 4. jest / vitest
    elif _JEST_TESTS_RE.search(text) or "No tests found" in text:
        recognized = True
        if "No tests found" not in text:
            for line in _JEST_TESTS_RE.findall(text):
                for cnt_s, label in re.findall(r"(\d+)\s+(passed|failed|skipped|todo)\b", line):
                    cnt = int(cnt_s)
                    if label == "passed":
                        passed += cnt
                    elif label == "failed":
                        failed += cnt
                    elif label in {"skipped", "todo"}:
                        skipped += cnt
            ran = passed + failed

    # 5. mocha
    elif _MOCHA_PASS_RE.search(text) or _MOCHA_FAIL_RE.search(text):
        recognized = True
        passed = sum(int(x) for x in _MOCHA_PASS_RE.findall(text))
        failed = sum(int(x) for x in _MOCHA_FAIL_RE.findall(text))
        skipped = sum(int(x) for x in _MOCHA_PEND_RE.findall(text))
        ran = passed + failed

    # 6. go test
    elif runner == "go" or _GO_PASS_RE.search(text) or _GO_FAIL_RE.search(text) or "[no test files]" in text or "no tests to run" in text:
        recognized = True
        p_cnt = len(_GO_PASS_RE.findall(text))
        f_cnt = len(_GO_FAIL_RE.findall(text))
        s_cnt = len(_GO_SKIP_LINE_RE.findall(text))
        if p_cnt or f_cnt or s_cnt:
            passed, failed, skipped = p_cnt, f_cnt, s_cnt
            ran = passed + failed
        elif "[no test files]" in text or "no tests to run" in text:
            ran = 0
        elif _GO_OK_PKG_RE.search(text):
            passed = len(_GO_OK_PKG_RE.findall(text))
            ran = passed

    empty_run = (not recognized) or (ran == 0)
    ok = recognized and not empty_run and failed == 0 and skipped == 0 and xfailed == 0 and filtered == 0
    reason = None
    if not recognized:
        reason = "unrecognized test runner output (fail-closed)"
    elif empty_run:
        reason = "zero tests ran"
    elif skipped > 0 or xfailed > 0:
        reason = f"test run had {skipped} skipped and {xfailed} xfailed test(s)"
    elif filtered > 0:
        reason = f"test run deselected or filtered {filtered} test(s)"
    elif failed > 0:
        reason = f"test run had {failed} failure(s)"

    return {
        "runner": runner,
        "ran": ran,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "xfailed": xfailed,
        "filtered": filtered,
        "empty_run": empty_run,
        "scoped": scoped,
        "ok": ok,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Git Baseline, Subagent Base Tracking, Override Store & Diff Check
# ---------------------------------------------------------------------------

def _git(cwd: str, *args: str, check: bool = True):
    import subprocess

    return subprocess.run(
        ["git", "-C", cwd, *args],
        check=check,
        capture_output=True,
        text=True,
    )


def _git_root(cwd: str) -> str:
    import subprocess

    try:
        out = _git(cwd, "rev-parse", "--show-toplevel").stdout.strip()
        if not out:
            raise TestIntegrityError(f"cannot determine git root for {cwd!r}")
        return os.path.realpath(out)
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise TestIntegrityError(f"git root lookup failed for {cwd!r}: {detail.strip()}") from exc


def _project_id(git_root: str) -> str:
    import hashlib
    import subprocess

    try:
        common = _git(git_root, "rev-parse", "--git-common-dir").stdout.strip()
        anchor = os.path.realpath(os.path.join(git_root, common) if not os.path.isabs(common) else common)
    except (OSError, subprocess.CalledProcessError):
        anchor = os.path.realpath(git_root)
    return hashlib.sha256(anchor.encode("utf-8", "surrogateescape")).hexdigest()[:24]


AGENT_ENV_MARKERS: tuple[str, ...] = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "ANTIGRAVITY_AGENT",
    "AGY_AGENT",
    "AGY_CONVERSATION_ID",
)


def resolve_base_sha(root: str, explicit_base: str | None = None) -> str:
    """Resolve and verify the commit SHA used as the diff baseline."""
    import subprocess

    git_root = _git_root(root)
    ref = (explicit_base or "").strip() or os.environ.get("DD_TEST_INTEGRITY_BASE", "").strip()
    if "\x00" in ref:
        raise TestIntegrityError("null byte in base commit reference")
    if not ref:
        branch = _git(git_root, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
        try:
            head_sha = _git(git_root, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = getattr(exc, "stderr", "") or str(exc)
            raise TestIntegrityError(f"cannot resolve base commit 'HEAD': {detail.strip()}") from exc
        if not head_sha:
            raise TestIntegrityError("empty commit SHA resolved for 'HEAD'")
        if branch and branch not in {"main", "master"}:
            for cand in ("origin/main", "main", "origin/master", "master"):
                cand_proc = _git(git_root, "rev-parse", "--verify", f"{cand}^{{commit}}", check=False)
                if cand_proc.returncode != 0:
                    continue
                mb_proc = _git(git_root, "merge-base", "HEAD", cand, check=False)
                if mb_proc.returncode == 0:
                    mb = mb_proc.stdout.strip()
                    if mb and mb != head_sha:
                        is_anc = _git(git_root, "merge-base", "--is-ancestor", mb, "HEAD", check=False)
                        if is_anc.returncode == 0:
                            return mb
        return head_sha

    try:
        sha = _git(git_root, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise TestIntegrityError(f"cannot resolve base commit {ref!r}: {detail.strip()}") from exc
    if not sha:
        raise TestIntegrityError(f"empty commit SHA resolved for {ref!r}")
    return sha


def override_dir() -> str:
    """Return the host-local state directory for test-integrity overrides and subagent bases."""
    return os.path.abspath(
        os.path.expanduser(
            os.environ.get("DD_TEST_INTEGRITY_DIR", "~/.config/development-department/test-integrity")
        )
    )


def _utc_now():
    import datetime

    return datetime.datetime.now(datetime.timezone.utc)


def _atomic_write_json(target_path: str, payload: dict) -> None:
    import json
    import tempfile

    directory = os.path.dirname(target_path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.chmod(tmp_path, 0o600)
            json.dump(payload, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp_path, target_path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _subagent_base_path(agent_id: str) -> str:
    import hashlib

    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", agent_id)
    digest = hashlib.sha256(agent_id.encode("utf-8", "surrogateescape")).hexdigest()[:12]
    base_dir = os.path.join(override_dir(), "subagent-bases")
    return os.path.join(base_dir, f"{safe[:48]}-{digest}.json")


def record_subagent_base(agent_id: str, cwd: str, base_sha: str | None = None) -> str | None:
    """Persist the starting commit SHA for a subagent invocation."""
    if not agent_id or not cwd or not os.path.isdir(cwd):
        return None
    try:
        git_root = _git_root(cwd)
        sha = resolve_base_sha(git_root, base_sha)
        pid = _project_id(git_root)
    except TestIntegrityError:
        return None

    record = {
        "version": 1,
        "agent_id": agent_id,
        "project_id": pid,
        "root": git_root,
        "base_sha": sha,
        "recorded_at": _utc_now().isoformat(),
    }
    _atomic_write_json(_subagent_base_path(agent_id), record)
    return sha


def resolve_subagent_base(agent_id: str, cwd: str) -> str | None:
    """Look up the persisted base SHA for ``agent_id`` bound to ``cwd``'s repo."""
    import json

    if not agent_id or not cwd or not os.path.isdir(cwd):
        return None
    path = _subagent_base_path(agent_id)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
        git_root = _git_root(cwd)
        if record.get("project_id") != _project_id(git_root):
            return None
        sha = record.get("base_sha")
        return sha if isinstance(sha, str) and sha else None
    except (OSError, ValueError, TestIntegrityError):
        return None


def _overrides_subdir() -> str:
    return os.path.join(override_dir(), "overrides")


def _iter_override_files() -> list[str]:
    found: list[str] = []
    for folder in (override_dir(), _overrides_subdir()):
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if name.startswith(".tmp-") or not name.endswith(".json"):
                continue
            full = os.path.join(folder, name)
            if os.path.islink(full) or os.path.isfile(full):
                found.append(full)
    return found


def _load_override_file(path: str) -> dict:
    import datetime
    import json

    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError) as exc:
        raise TestIntegrityError(f"corrupt override file {path}: {exc}") from exc
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1:
        raise TestIntegrityError(f"corrupt override file {path}: invalid envelope")
    for req in ("id", "project_id", "base_sha", "files", "expires_at"):
        if req not in record:
            raise TestIntegrityError(f"corrupt override file {path}: missing '{req}'")
    if not isinstance(record["id"], str) or not _HEX_ID_RE.fullmatch(record["id"]):
        raise TestIntegrityError(f"corrupt override file {path}: invalid 'id'")
    if "revoked" in record and not isinstance(record["revoked"], bool):
        raise TestIntegrityError(f"corrupt override file {path}: invalid 'revoked' flag")
    if not isinstance(record["files"], list) or not all(isinstance(x, str) for x in record["files"]):
        raise TestIntegrityError(f"corrupt override file {path}: invalid 'files' list")
    try:
        datetime.datetime.fromisoformat(str(record["expires_at"]))
    except ValueError as exc:
        raise TestIntegrityError(f"corrupt override file {path}: invalid 'expires_at'") from exc
    return record


def grant_override(
    root: str,
    files: list[str],
    reason: str,
    *,
    base_sha: str | None = None,
    plan_path: str = "",
    ttl_hours: int = 24,
) -> dict:
    """Create a scoped, time-bound, base-SHA-bound override for explicit test files."""
    import datetime
    import uuid

    active_markers = [marker for marker in AGENT_ENV_MARKERS if os.environ.get(marker, "").strip()]
    if active_markers:
        raise TestIntegrityError(
            f"grant_override cannot run inside an agent session (detected {', '.join(active_markers)})"
        )
    if not files:
        raise TestIntegrityError("grant_override requires at least one file path")
    if not reason or not reason.strip():
        raise TestIntegrityError("grant_override requires a non-empty reason")
    if type(ttl_hours) is not int or ttl_hours < 1 or ttl_hours > 168:
        raise TestIntegrityError("ttl_hours must be an integer between 1 and 168")

    git_root = _git_root(root)
    real_root = os.path.realpath(git_root)
    pid = _project_id(git_root)
    sha = resolve_base_sha(git_root, base_sha)

    norm_files: list[str] = []
    for raw in files:
        if "\x00" in raw:
            raise TestIntegrityError("null byte in override file path")
        abs_f = os.path.abspath(os.path.join(real_root, raw) if not os.path.isabs(raw) else raw)
        real_f = os.path.realpath(abs_f)
        rel = os.path.relpath(real_f, real_root).replace("\\", "/")
        if rel == ".." or rel.startswith("../"):
            raise TestIntegrityError(f"override file {raw!r} escapes repository root")
        norm_files.append(_norm_rel(rel))

    now = _utc_now()
    expires = now + datetime.timedelta(hours=ttl_hours)
    oid = uuid.uuid4().hex
    record = {
        "version": 1,
        "id": oid,
        "project_id": pid,
        "root": git_root,
        "base_sha": sha,
        "files": sorted(set(norm_files)),
        "reason": reason.strip(),
        "plan_path": plan_path,
        "created_at": now.isoformat(),
        "expires_at": expires.isoformat(),
        "revoked": False,
    }
    _atomic_write_json(os.path.join(_overrides_subdir(), f"{oid}.json"), record)
    return record


def active_overrides(root: str, base_sha: str | None = None) -> list[dict]:
    """Return active non-expired overrides matching ``root`` and ``base_sha`` (fail-closed on corrupt JSON)."""
    import datetime

    git_root = _git_root(root)
    pid = _project_id(git_root)
    sha = resolve_base_sha(git_root, base_sha)
    now = _utc_now()

    active: list[dict] = []
    for path in _iter_override_files():
        record = _load_override_file(path)
        if record.get("revoked"):
            continue
        expires = datetime.datetime.fromisoformat(str(record["expires_at"]))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=datetime.timezone.utc)
        if expires <= now:
            continue
        if record.get("project_id") == pid and record.get("base_sha") == sha:
            active.append(record)
    return sorted(active, key=lambda r: str(r.get("created_at", "")))


def revoke_override(
    root: str,
    override_id: str | None = None,
    *,
    all_overrides: bool = False,
) -> int:
    """Revoke a specific override ID or all overrides for ``root``."""
    if not all_overrides and not override_id:
        raise TestIntegrityError("revoke_override requires override_id or all_overrides=True")
    if override_id is not None and not _HEX_ID_RE.fullmatch(override_id):
        raise TestIntegrityError(f"invalid override id: {override_id!r}")

    git_root = _git_root(root)
    pid = _project_id(git_root)
    revoked_count = 0

    for path in _iter_override_files():
        record = _load_override_file(path)
        if record.get("project_id") != pid or record.get("revoked"):
            continue
        if all_overrides or record.get("id") == override_id:
            record["revoked"] = True
            record["revoked_at"] = _utc_now().isoformat()
            _atomic_write_json(path, record)
            revoked_count += 1
    return revoked_count


def _git_show_optional(git_root: str, sha: str, rel_path: str) -> str:
    import subprocess

    proc = subprocess.run(
        ["git", "-C", git_root, "show", f"{sha}:{rel_path}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", errors="replace")


def check_diff(
    root: str,
    base_sha: str | None = None,
    *,
    include_overrides: bool = True,
) -> dict:
    """Inspect committed, staged, unstaged, and untracked changes against ``base_sha``."""
    import subprocess

    try:
        git_root = _git_root(root)
        resolved_base = resolve_base_sha(git_root, base_sha)
    except TestIntegrityError as exc:
        err = _make_finding("", 0, "git_error", str(exc), overridable=False)
        return {
            "ok": False,
            "root": os.path.abspath(root),
            "base_sha": base_sha,
            "findings": [err],
            "blocking_findings": [err],
            "overridden_findings": [],
            "active_overrides": [],
            "error": str(exc),
        }

    try:
        diff_raw = subprocess.run(
            ["git", "-C", git_root, "diff", "--name-status", "-z", "--no-renames", resolved_base],
            check=True,
            capture_output=True,
        ).stdout
        untracked_raw = subprocess.run(
            ["git", "-C", git_root, "ls-files", "-z", "--others", "--exclude-standard"],
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", b"")
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        msg = f"git diff failed: {detail.strip() or exc}"
        err = _make_finding("", 0, "git_error", msg, overridable=False)
        return {
            "ok": False,
            "root": git_root,
            "base_sha": resolved_base,
            "findings": [err],
            "blocking_findings": [err],
            "overridden_findings": [],
            "active_overrides": [],
            "error": msg,
        }

    changed: dict[str, str] = {}
    tokens = [t.decode("utf-8", errors="surrogateescape") for t in diff_raw.split(b"\0") if t]
    i = 0
    while i + 1 < len(tokens):
        status = tokens[i][0]
        rel = _norm_rel(tokens[i + 1])
        changed[rel] = status
        i += 2

    for raw_u in untracked_raw.split(b"\0"):
        if raw_u:
            rel = _norm_rel(raw_u.decode("utf-8", errors="surrogateescape"))
            changed.setdefault(rel, "A")

    findings: list[dict] = []
    for rel in sorted(changed):
        if not (is_test_file(rel) or is_test_config_file(rel)):
            continue
        status = changed[rel]
        before_src = "" if status == "A" else _git_show_optional(git_root, resolved_base, rel)
        full_path = os.path.join(git_root, rel)
        if status == "D" or not os.path.isfile(full_path):
            after_src = ""
        else:
            try:
                with open(full_path, encoding="utf-8", errors="replace") as f:
                    after_src = f.read()
            except OSError as exc:
                findings.append(
                    _make_finding(rel, 0, "unreadable_file", f"Cannot read modified test file: {exc}", overridable=False)
                )
                continue

        if is_test_config_file(rel):
            file_findings = analyze_multilang_test_diff(before_src, after_src, rel)
        elif rel.endswith(".py"):
            file_findings = analyze_python_test_diff(before_src, after_src, rel)
        else:
            file_findings = analyze_multilang_test_diff(before_src, after_src, rel)

        if status == "D" and not file_findings:
            file_findings.append(
                _make_finding(rel, 1, "deleted_test_file", f"Test or config file '{rel}' was deleted")
            )
        findings.extend(file_findings)

    overrides: list[dict] = []
    error: str | None = None
    if include_overrides:
        try:
            overrides = active_overrides(git_root, base_sha=resolved_base)
        except TestIntegrityError as exc:
            error = str(exc)
            findings.append(_make_finding("", 0, "override_corrupt", error, overridable=False))

    covered_files: set[str] = set()
    for ov in overrides:
        covered_files.update(_norm_rel(f) for f in ov.get("files", []) if isinstance(f, str))

    blocking: list[dict] = []
    overridden: list[dict] = []
    for item in findings:
        if item.get("overridable", True) and item.get("file") in covered_files:
            overridden.append(item)
        else:
            blocking.append(item)

    return {
        "ok": len(blocking) == 0 and error is None,
        "root": git_root,
        "base_sha": resolved_base,
        "findings": findings,
        "blocking_findings": blocking,
        "overridden_findings": overridden,
        "active_overrides": overrides,
        "error": error,
    }
