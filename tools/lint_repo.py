#!/usr/bin/env python3
"""Stdlib-only repository linter for development-department.

Checks:
- Python syntax across repo Python directories
- Python AST hygiene (bare ``except:``, ``open()`` outside context managers)
- Shell script syntax via ``bash -n``
- Strict UTF-8 JSON validity and duplicate-key detection
- Optional external tools (``ruff``, ``shellcheck``) auto-detected via PATH
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

PYTHON_DIRS: tuple[str, ...] = (
    "hooks",
    "agy-plugin/hooks",
    "tools",
    "tests",
    "improve",
    "optimize",
    "observer",
)

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".tox",
        "build",
        "dist",
        ".mypy_cache",
        ".ruff_cache",
    }
)

_BASH_LINE_RE = re.compile(r": line (\d+):")


@dataclass(frozen=True)
class LintIssue:
    """Single lint finding."""

    file: str
    line: int
    code: str
    message: str
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _rel_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _iter_files(root: Path, suffix: str, subdirs: tuple[str, ...] | None = None) -> list[Path]:
    """Walk ``root`` (or specified ``subdirs``) returning sorted files with ``suffix``."""
    roots: list[Path]
    if subdirs is None:
        roots = [root]
    else:
        roots = [root / sub for sub in subdirs if (root / sub).exists()]

    seen: set[Path] = set()
    found: list[Path] = []
    for base in roots:
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                if name.endswith(suffix):
                    full = Path(dirpath) / name
                    resolved = full.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        found.append(full)
    return found


def check_python_syntax(root: Path) -> list[LintIssue]:
    """Compile all Python files in repo Python directories."""
    issues: list[LintIssue] = []
    for path in _iter_files(root, ".py", PYTHON_DIRS):
        rel = _rel_path(path, root)
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            issues.append(LintIssue(file=rel, line=0, code="PY001", message=f"Failed to read UTF-8: {exc}"))
            continue
        try:
            compile(source, rel, "exec")
        except (SyntaxError, ValueError) as exc:
            lineno = getattr(exc, "lineno", None) or 0
            msg = getattr(exc, "msg", str(exc))
            issues.append(LintIssue(file=rel, line=lineno, code="PY001", message=f"Syntax error: {msg}"))
    return issues


def _is_open_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name) and func.id == "open":
        return True
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "open"
        and isinstance(func.value, ast.Name)
        and func.value.id in {"io", "builtins"}
    ):
        return True
    return False


class _AstHygieneVisitor(ast.NodeVisitor):
    """AST visitor checking bare ``except:`` and unmanaged ``open()`` calls."""

    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.issues: list[LintIssue] = []
        self._in_context_expr = 0

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is None:
            self.issues.append(
                LintIssue(
                    file=self.rel,
                    line=node.lineno,
                    code="PY101",
                    message="Bare 'except:' clause; catch a specific exception type",
                )
            )
        self.generic_visit(node)

    def _visit_with_node(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            self._in_context_expr += 1
            try:
                self.visit(item.context_expr)
            finally:
                self._in_context_expr -= 1
            if item.optional_vars is not None:
                self.visit(item.optional_vars)
        for stmt in node.body:
            self.visit(stmt)

    def visit_With(self, node: ast.With) -> None:
        self._visit_with_node(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._visit_with_node(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"enter_context", "enterContext"}:
            self.visit(node.func)
            self._in_context_expr += 1
            try:
                for arg in node.args:
                    self.visit(arg)
                for kw in node.keywords:
                    self.visit(kw.value)
            finally:
                self._in_context_expr -= 1
            return

        if _is_open_call(node) and self._in_context_expr == 0:
            self.issues.append(
                LintIssue(
                    file=self.rel,
                    line=node.lineno,
                    code="PY102",
                    message="open() called outside a 'with' context manager",
                )
            )
        self.generic_visit(node)


def check_python_ast(root: Path) -> list[LintIssue]:
    """Check Python AST hygiene across repo Python directories."""
    issues: list[LintIssue] = []
    for path in _iter_files(root, ".py", PYTHON_DIRS):
        rel = _rel_path(path, root)
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
            # Syntax/read errors are reported by check_python_syntax.
            continue
        visitor = _AstHygieneVisitor(rel)
        visitor.visit(tree)
        issues.extend(visitor.issues)
    return issues


def check_shell_syntax(root: Path) -> list[LintIssue]:
    """Validate all ``*.sh`` files using ``bash -n``."""
    sh_files = _iter_files(root, ".sh")
    if not sh_files:
        return []

    bash_bin = shutil.which("bash")
    if not bash_bin:
        return [LintIssue(file="", line=0, code="SH000", message="'bash' not found in PATH")]

    issues: list[LintIssue] = []
    for path in sh_files:
        rel = _rel_path(path, root)
        proc = subprocess.run(
            [bash_bin, "-n", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            stderr = (proc.stderr or proc.stdout or "shell syntax error").strip()
            match = _BASH_LINE_RE.search(stderr)
            lineno = int(match.group(1)) if match else 0
            first_line = stderr.splitlines()[0] if stderr else "shell syntax error"
            issues.append(LintIssue(file=rel, line=lineno, code="SH001", message=first_line))
    return issues


def check_json_files(root: Path) -> list[LintIssue]:
    """Validate strict UTF-8 JSON and detect duplicate object keys."""
    issues: list[LintIssue] = []
    for path in _iter_files(root, ".json"):
        rel = _rel_path(path, root)
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            issues.append(LintIssue(file=rel, line=0, code="JSON001", message=f"Invalid UTF-8 JSON: {exc}"))
            continue

        duplicates: list[str] = []

        def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            obj: dict[str, Any] = {}
            for key, value in pairs:
                if key in obj:
                    duplicates.append(key)
                obj[key] = value
            return obj

        try:
            json.loads(raw, object_pairs_hook=_reject_duplicates)
        except json.JSONDecodeError as exc:
            issues.append(LintIssue(file=rel, line=exc.lineno, code="JSON001", message=f"Invalid JSON: {exc.msg}"))
            continue

        for key in duplicates:
            issues.append(LintIssue(file=rel, line=0, code="JSON002", message=f"Duplicate JSON key: {key!r}"))
    return issues


def _run_ruff(ruff_bin: str, root: Path) -> list[LintIssue]:
    proc = subprocess.run(
        [ruff_bin, "check", "--output-format", "json", "."],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return []

    issues: list[LintIssue] = []
    try:
        findings = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        msg = (proc.stderr or proc.stdout or f"ruff exited with code {proc.returncode}").strip()
        return [LintIssue(file="", line=0, code="RUFF", message=msg)]

    if not isinstance(findings, list):
        return [LintIssue(file="", line=0, code="RUFF", message=f"ruff exited with code {proc.returncode}")]

    for item in findings:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename", ""))
        rel = _rel_path(Path(filename), root) if filename else ""
        loc = item.get("location") or {}
        lineno = int(loc.get("row", 0)) if isinstance(loc, dict) else 0
        code = str(item.get("code") or "RUFF")
        message = str(item.get("message") or "ruff violation")
        issues.append(LintIssue(file=rel, line=lineno, code=code, message=message))

    if not issues:
        msg = (proc.stderr or proc.stdout or f"ruff exited with code {proc.returncode}").strip()
        issues.append(LintIssue(file="", line=0, code="RUFF", message=msg))
    return issues


def _run_shellcheck(shellcheck_bin: str, root: Path) -> list[LintIssue]:
    sh_files = _iter_files(root, ".sh")
    if not sh_files:
        return []

    proc = subprocess.run(
        [shellcheck_bin, "--format=json", *[str(p) for p in sh_files]],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return []

    issues: list[LintIssue] = []
    try:
        findings = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        msg = (proc.stderr or proc.stdout or f"shellcheck exited with code {proc.returncode}").strip()
        return [LintIssue(file="", line=0, code="SHELLCHECK", message=msg)]

    if not isinstance(findings, list):
        return [LintIssue(file="", line=0, code="SHELLCHECK", message=f"shellcheck exited with code {proc.returncode}")]

    for item in findings:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("file", ""))
        rel = _rel_path(Path(filename), root) if filename else ""
        lineno = int(item.get("line", 0))
        raw_code = item.get("code")
        code = f"SC{raw_code}" if raw_code is not None else "SHELLCHECK"
        level = str(item.get("level", "error")).lower()
        severity = "error" if level in {"error", "warning"} else "warning"
        message = str(item.get("message") or "shellcheck finding")
        issues.append(LintIssue(file=rel, line=lineno, code=code, message=message, severity=severity))

    if not issues:
        msg = (proc.stderr or proc.stdout or f"shellcheck exited with code {proc.returncode}").strip()
        issues.append(LintIssue(file="", line=0, code="SHELLCHECK", message=msg))
    return issues


def check_external_tools(
    root: Path,
    strict: bool,
    skipped_tools: list[str] | None = None,
) -> list[LintIssue]:
    """Auto-detect and run ``ruff`` and ``shellcheck`` when installed."""
    issues: list[LintIssue] = []

    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        issues.extend(_run_ruff(ruff_bin, root))
    else:
        if skipped_tools is not None:
            skipped_tools.append("ruff")
        if strict:
            issues.append(
                LintIssue(
                    file="",
                    line=0,
                    code="EXT001",
                    message="Required external tool 'ruff' not found in PATH",
                )
            )

    shellcheck_bin = shutil.which("shellcheck")
    if shellcheck_bin:
        issues.extend(_run_shellcheck(shellcheck_bin, root))
    else:
        if skipped_tools is not None:
            skipped_tools.append("shellcheck")
        if strict:
            issues.append(
                LintIssue(
                    file="",
                    line=0,
                    code="EXT001",
                    message="Required external tool 'shellcheck' not found in PATH",
                )
            )

    return issues


def run_lint(root: Path, strict_tools: bool = False) -> dict[str, Any]:
    """Run all stdlib and auto-detected external lint checks."""
    start = time.perf_counter()
    skipped_tools: list[str] = []
    issues: list[LintIssue] = []
    issues.extend(check_python_syntax(root))
    issues.extend(check_python_ast(root))
    issues.extend(check_shell_syntax(root))
    issues.extend(check_json_files(root))
    issues.extend(check_external_tools(root, strict=strict_tools, skipped_tools=skipped_tools))
    duration_ms = round((time.perf_counter() - start) * 1000, 2)
    ok = not any(issue.severity == "error" for issue in issues)
    return {
        "ok": ok,
        "issues": [issue.to_dict() for issue in issues],
        "skipped_tools": skipped_tools,
        "duration_ms": duration_ms,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stdlib-only repository linter.")
    parser.add_argument(
        "--strict-tools",
        action="store_true",
        help="Fail if optional external tools (ruff, shellcheck) are missing from PATH.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory to lint.",
    )
    args = parser.parse_args(argv)

    result = run_lint(args.root.resolve(), strict_tools=args.strict_tools)

    if args.json_output:
        print(json.dumps(result, indent=2))
    else:
        for item in result["issues"]:
            loc = f"{item['file']}:{item['line']}" if item["file"] else "<repo>"
            print(f"{loc}: [{item['code']}] ({item['severity']}) {item['message']}")
        if result["skipped_tools"]:
            print(f"Skipped external tools (not in PATH): {', '.join(result['skipped_tools'])}")
        status = "PASS" if result["ok"] else "FAIL"
        print(f"lint_repo: {status} ({len(result['issues'])} issue(s), {result['duration_ms']}ms)")

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
