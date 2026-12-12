#!/usr/bin/env python3
"""Static and dynamic security tests covering both Claude and Gemini/Antigravity runtimes.

Covers:
- AST scan of runtime Python code for banned dynamic execution and shell=True calls
- Tracked-file scan for accidentally committed live secret literals
- Dual-runtime adversarial tests for live_key_guard.py and agy_live_key_guard.py
- Adversarial tests for agy_readonly_guard.py and readonly_guard.py
- Adversarial tests for observer/discovery/command_guard.py
- Path traversal and null-byte validation in hooks/verification.py
"""

from __future__ import annotations

import ast
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.mocks import TempGitRepo  # noqa: E402

CLAUDE_HOOKS = REPO_ROOT / "hooks"
AGY_HOOKS = REPO_ROOT / "agy-plugin" / "hooks"
COMMAND_GUARD = REPO_ROOT / "observer" / "discovery" / "command_guard.py"

_RUNTIME_TEST_PREFIX_MODULES: frozenset[str] = frozenset(
    {
        "hooks/test_integrity.py",
        "hooks/test_integrity_guard.py",
        "tools/test_integrity.py",
    }
)

RUNTIME_PYTHON_DIRS: tuple[str, ...] = (
    "hooks",
    "agy-plugin/hooks",
    "tools",
    "improve",
    "optimize",
    "observer",
)

BANNED_DIRECT_CALLS: frozenset[str] = frozenset({"eval", "exec"})
BANNED_QUALIFIED_CALLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("builtins", "eval"),
        ("builtins", "exec"),
        ("pickle", "load"),
        ("pickle", "loads"),
        ("os", "popen"),
        ("os", "system"),
        ("subprocess", "getoutput"),
        ("subprocess", "getstatusoutput"),
    }
)
SUBPROCESS_CALL_NAMES: frozenset[str] = frozenset(
    {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
)

LIVE_SECRET_PATTERNS: dict[str, re.Pattern[str]] = {
    "anthropic": re.compile(r"sk-ant-api03-[A-Za-z0-9_-]{20,}"),
    "google": re.compile(r"AIzaSy[0-9A-Za-z_-]{33}"),
    "stripe": re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{10,}"),
    "aws": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "github": re.compile(r"\bghp_[A-Za-z0-9]{36}\b"),
}


def _is_test_path(path: Path) -> bool:
    if path.as_posix() in _RUNTIME_TEST_PREFIX_MODULES:
        return False
    return "tests" in path.parts or path.name.startswith("test_")


def _iter_runtime_python_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for rel_dir in RUNTIME_PYTHON_DIRS:
        base = root / rel_dir
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(root)
            if _is_test_path(rel):
                continue
            files.append(path)
    return files


def scan_ast_source(source: str, filename: str = "<memory>") -> list[str]:
    """Return security findings for banned calls or subprocess(..., shell=True)."""
    tree = ast.parse(source, filename=filename)
    module_aliases: dict[str, str] = {}
    symbol_aliases: dict[str, tuple[str, str]] = {}
    findings: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                module_aliases[local] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                symbol_aliases[local] = (node.module, alias.name)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        lineno = getattr(node, "lineno", 0)

        if isinstance(func, ast.Name):
            if func.id in BANNED_DIRECT_CALLS:
                findings.append(f"{filename}:{lineno}: banned call {func.id}()")
            elif func.id in symbol_aliases:
                mod, attr = symbol_aliases[func.id]
                if (mod, attr) in BANNED_QUALIFIED_CALLS:
                    findings.append(f"{filename}:{lineno}: banned call {mod}.{attr}()")
                if mod == "subprocess" and attr in SUBPROCESS_CALL_NAMES and _has_truthy_shell_kwarg(node):
                    findings.append(f"{filename}:{lineno}: subprocess.{attr}(..., shell=True)")

        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            mod = module_aliases.get(func.value.id, func.value.id)
            if (mod, func.attr) in BANNED_QUALIFIED_CALLS:
                findings.append(f"{filename}:{lineno}: banned call {mod}.{func.attr}()")
            if mod == "subprocess" and _has_truthy_shell_kwarg(node):
                findings.append(f"{filename}:{lineno}: subprocess.{func.attr}(..., shell=True)")

    return findings


def _has_truthy_shell_kwarg(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg != "shell":
            continue
        if isinstance(kw.value, ast.Constant) and bool(kw.value.value):
            return True
    return False


def scan_text_for_live_secrets(text: str) -> list[tuple[str, str]]:
    """Return (provider, matched_prefix) tuples for any live secret literal found in text."""
    hits: list[tuple[str, str]] = []
    for provider, pattern in LIVE_SECRET_PATTERNS.items():
        for match in pattern.finditer(text):
            hits.append((provider, match.group(0)[:16]))
    return hits


def _run_script(
    script_path: Path,
    stdin_text: str,
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, **(env or {})}
    return subprocess.run(
        [sys.executable, "-I", str(script_path)],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=merged_env,
        cwd=str(cwd or REPO_ROOT),
        check=False,
    )


def _synth_keys() -> dict[str, str]:
    """Build synthetic key strings dynamically so no live-shaped literals appear in source."""
    return {
        "stripe_sk_live": "sk" + "_live_" + "1234567890abcdef",
        "stripe_rk_live": "rk" + "_live_" + "ABCDEF1234567890",
        "stripe_sk_test": "sk" + "_test_" + "1234567890abcdef",
        "stripe_pk_live": "pk" + "_live_" + "1234567890abcdef",
        "aws": "AK" + "IA" + "IOSFODNN7EXAMPLE",
        "anthropic": "sk-ant-" + "api03-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",
        "google": "AIza" + "Sy" + "DummyKeyMaterial0123456789abcdef_",
        "github": "ghp" + "_" + "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8",
    }


class TestStaticSecurityScans(unittest.TestCase):
    """Repository-wide AST and tracked-file secret scans."""

    def test_runtime_python_has_no_dangerous_dynamic_execution_or_shell_true(self) -> None:
        runtime_files = _iter_runtime_python_files(REPO_ROOT)
        self.assertGreaterEqual(len(runtime_files), 15, "expected runtime Python files to scan")

        violations: list[str] = []
        for path in runtime_files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            source = path.read_text(encoding="utf-8")
            violations.extend(scan_ast_source(source, filename=rel))

        self.assertEqual(violations, [], "Security AST violations found:\n" + "\n".join(violations))

    def test_ast_scanner_catches_synthetic_violations_and_allows_safe_code(self) -> None:
        unsafe_snippets = [
            "eval('1 + 1')",
            "exec('x = 1')",
            "import builtins\nbuiltins.eval('1')",
            "import pickle\npickle.load(f)",
            "import pickle\npickle.loads(b'data')",
            "from pickle import loads\nloads(b'data')",
            "import os\nos.popen('id')",
            "import os\nos.system('id')",
            "from os import system\nsystem('id')",
            "import subprocess\nsubprocess.getoutput('id')",
            "import subprocess\nsubprocess.getstatusoutput('id')",
            "import subprocess\nsubprocess.run('id', shell=True)",
            "from subprocess import Popen\nPopen('id', shell=True)",
            "import subprocess as sp\nsp.check_output('id', shell=1)",
        ]
        for snippet in unsafe_snippets:
            with self.subTest(snippet=snippet):
                self.assertTrue(scan_ast_source(snippet), f"scanner missed unsafe snippet: {snippet}")

        safe_snippet = (
            "import subprocess\n"
            "subprocess.run(['git', 'status'], shell=False, check=True)\n"
        )
        self.assertEqual(scan_ast_source(safe_snippet), [])

    def test_tracked_files_contain_no_live_secret_literals(self) -> None:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
            capture_output=True,
            text=True,
            check=True,
        )
        tracked = [Path(p) for p in proc.stdout.split("\0") if p]
        self.assertGreater(len(tracked), 20, "expected tracked repository files")

        scanned = 0
        findings: list[str] = []
        for rel in tracked:
            if _is_test_path(rel):
                continue
            full = REPO_ROOT / rel
            if not full.is_file():
                continue
            try:
                text = full.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            scanned += 1
            for provider, prefix in scan_text_for_live_secrets(text):
                findings.append(f"{rel.as_posix()}: {provider} ({prefix}...)")

        self.assertGreater(scanned, 20)
        self.assertEqual(findings, [], "Live secret literals committed:\n" + "\n".join(findings))

    def test_secret_scanner_catches_synthetic_live_keys_and_ignores_safe_keys(self) -> None:
        keys = _synth_keys()
        for name in ("stripe_sk_live", "stripe_rk_live", "aws", "anthropic", "google", "github"):
            with self.subTest(key=name):
                self.assertTrue(
                    scan_text_for_live_secrets(f"TOKEN={keys[name]}"),
                    f"secret scanner failed to match {name}",
                )

        for safe in ("stripe_sk_test", "stripe_pk_live"):
            with self.subTest(safe_key=safe):
                self.assertEqual(scan_text_for_live_secrets(f"TOKEN={keys[safe]}"), [])

    def test_runtime_scan_includes_test_integrity_modules_with_no_violations(self) -> None:
        scanned_rels = {p.relative_to(REPO_ROOT).as_posix() for p in _iter_runtime_python_files(REPO_ROOT)}
        expected = (
            "hooks/test_integrity.py",
            "hooks/test_integrity_guard.py",
            "agy-plugin/hooks/agy_test_integrity_guard.py",
            "tools/test_integrity.py",
        )
        for rel in expected:
            with self.subTest(module=rel):
                self.assertIn(rel, scanned_rels, f"runtime AST scan skipped {rel}")
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(scan_ast_source(src, filename=rel), [])
                self.assertEqual(scan_text_for_live_secrets(src), [])


class TestLiveKeyGuardsDualRuntime(unittest.TestCase):
    """Adversarial tests for both Claude and Antigravity live key guards."""

    def test_claude_live_key_guard_handles_malformed_and_truncated_json(self) -> None:
        for raw in ("", "{truncated", "not-json", '{"tool_input":'):
            with self.subTest(stdin=raw):
                proc = _run_script(CLAUDE_HOOKS / "live_key_guard.py", raw)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stderr, "")
                self.assertEqual(proc.stdout.strip(), "")

    def test_agy_live_key_guard_handles_malformed_and_truncated_json(self) -> None:
        for raw in ("", "{truncated", "not-json", "[]", "null"):
            with self.subTest(stdin=raw):
                proc = _run_script(
                    AGY_HOOKS / "agy_live_key_guard.py",
                    raw,
                    cwd=REPO_ROOT / "agy-plugin",
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stderr, "")
                out = json.loads(proc.stdout)
                self.assertEqual(out.get("decision"), "allow")

    def test_dual_runtime_blocks_stripe_live_keys_without_echoing_secret(self) -> None:
        keys = _synth_keys()
        for label in ("stripe_sk_live", "stripe_rk_live"):
            secret = keys[label]
            with self.subTest(key=label):
                claude_payload = json.dumps({"tool_input": {"nested": {"env": [f"KEY={secret}"]}}})
                c_proc = _run_script(CLAUDE_HOOKS / "live_key_guard.py", claude_payload)
                self.assertEqual(c_proc.returncode, 0)
                self.assertEqual(c_proc.stderr, "")
                c_out = json.loads(c_proc.stdout)
                self.assertEqual(c_out["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertNotIn(secret, c_proc.stdout)
                self.assertNotIn(secret, c_proc.stderr)

                agy_payload = json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "toolCall": {"name": "write_file", "args": {"Content": {"secret": secret}}},
                    }
                )
                a_proc = _run_script(
                    AGY_HOOKS / "agy_live_key_guard.py",
                    agy_payload,
                    cwd=REPO_ROOT / "agy-plugin",
                )
                self.assertEqual(a_proc.returncode, 0)
                self.assertEqual(a_proc.stderr, "")
                a_out = json.loads(a_proc.stdout)
                self.assertEqual(a_out.get("decision"), "deny")
                self.assertNotIn(secret, a_proc.stdout)
                self.assertNotIn(secret, a_proc.stderr)

    def test_dual_runtime_allows_stripe_test_and_publishable_keys(self) -> None:
        keys = _synth_keys()
        for label in ("stripe_sk_test", "stripe_pk_live"):
            token = keys[label]
            with self.subTest(key=label):
                c_proc = _run_script(
                    CLAUDE_HOOKS / "live_key_guard.py",
                    json.dumps({"tool_input": {"content": token}}),
                )
                self.assertEqual(c_proc.returncode, 0)
                self.assertEqual(c_proc.stdout.strip(), "")

                a_proc = _run_script(
                    AGY_HOOKS / "agy_live_key_guard.py",
                    json.dumps(
                        {
                            "hookEventName": "PreToolUse",
                            "toolCall": {"name": "write_file", "args": {"Content": token}},
                        }
                    ),
                    cwd=REPO_ROOT / "agy-plugin",
                )
                self.assertEqual(a_proc.returncode, 0)
                self.assertEqual(json.loads(a_proc.stdout).get("decision"), "allow")

    def test_dual_runtime_handles_non_stripe_provider_keys_per_guard_contract(self) -> None:
        """Verify AWS, Anthropic, and Gemini/Google payloads match LIVE_SECRET contract cleanly."""
        if str(CLAUDE_HOOKS) not in sys.path:
            sys.path.insert(0, str(CLAUDE_HOOKS))
        import live_key_guard  # noqa: E402

        keys = _synth_keys()
        for label in ("aws", "anthropic", "google"):
            token = keys[label]
            expected_block = bool(live_key_guard.LIVE_SECRET.search(token))
            with self.subTest(provider=label):
                c_proc = _run_script(
                    CLAUDE_HOOKS / "live_key_guard.py",
                    json.dumps({"tool_input": {"content": f"KEY={token}"}}),
                )
                self.assertEqual(c_proc.returncode, 0)
                self.assertEqual(c_proc.stderr, "")
                if expected_block:
                    self.assertEqual(
                        json.loads(c_proc.stdout)["hookSpecificOutput"]["permissionDecision"],
                        "deny",
                    )
                else:
                    self.assertEqual(c_proc.stdout.strip(), "")

                a_proc = _run_script(
                    AGY_HOOKS / "agy_live_key_guard.py",
                    json.dumps(
                        {
                            "hookEventName": "PreToolUse",
                            "toolCall": {"name": "write_file", "args": {"Content": f"KEY={token}"}},
                        }
                    ),
                    cwd=REPO_ROOT / "agy-plugin",
                )
                self.assertEqual(a_proc.returncode, 0)
                self.assertEqual(a_proc.stderr, "")
                expected_decision = "deny" if expected_block else "allow"
                self.assertEqual(json.loads(a_proc.stdout).get("decision"), expected_decision)


class TestReadonlyGuardsAdversarial(unittest.TestCase):
    """Adversarial tests for agy_readonly_guard.py and hooks/readonly_guard.py."""

    def _register_readonly_child(
        self,
        tmp_dir: str,
        *,
        root_id: str = "root-sec",
        child_id: str = "child-sec",
        role: str = "security-reviewer",
    ) -> tuple[dict[str, str], str]:
        env = {"AGY_ROLE_STATE_DIR": tmp_dir}
        _run_script(
            AGY_HOOKS / "agy_readonly_guard.py",
            json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": root_id,
                    "rootConversationId": root_id,
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": {"TypeName": role, "Prompt": "Audit security posture"},
                    },
                }
            ),
            env=env,
            cwd=REPO_ROOT / "agy-plugin",
        )
        tx_path = os.path.join(tmp_dir, f"{child_id}.jsonl")
        with open(tx_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": "Audit security posture"}) + "\n")
        return env, tx_path

    def test_agy_readonly_guard_handles_malformed_json_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGY_ROLE_STATE_DIR": tmp}
            for raw in ("", "{bad-json", "[]", "123", "null"):
                with self.subTest(stdin=raw):
                    proc = _run_script(
                        AGY_HOOKS / "agy_readonly_guard.py",
                        raw,
                        env=env,
                        cwd=REPO_ROOT / "agy-plugin",
                    )
                    self.assertEqual(proc.returncode, 0)
                    self.assertEqual(proc.stderr, "")
                    self.assertEqual(json.loads(proc.stdout).get("decision"), "allow")

    def test_agy_readonly_guard_handles_null_bytes_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, tx_path = self._register_readonly_child(tmp)

            for cmd in ("rm -rf /tmp/file\x00", "echo pwn > /tmp/file\x00"):
                with self.subTest(cmd=cmd):
                    proc = _run_script(
                        AGY_HOOKS / "agy_readonly_guard.py",
                        json.dumps(
                            {
                                "hookEventName": "PreToolUse",
                                "conversationId": "child-sec",
                                "rootConversationId": "root-sec",
                                "transcriptPath": tx_path,
                                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                            }
                        ),
                        env=env,
                        cwd=REPO_ROOT / "agy-plugin",
                    )
                    self.assertEqual(proc.returncode, 0)
                    self.assertEqual(proc.stderr, "")
                    self.assertEqual(json.loads(proc.stdout).get("decision"), "deny")

            # Null bytes in transcriptPath and rootConversationId must not crash the hook.
            proc = _run_script(
                AGY_HOOKS / "agy_readonly_guard.py",
                json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "child-null\x00id",
                        "rootConversationId": "root-sec",
                        "transcriptPath": "/tmp/transcript\x00.jsonl",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                    }
                ),
                env=env,
                cwd=REPO_ROOT / "agy-plugin",
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stderr, "")
            self.assertIn(json.loads(proc.stdout).get("decision"), ("allow", "deny"))

    def test_agy_readonly_guard_blocks_path_traversal_writes_and_confines_role_state(self) -> None:
        with tempfile.TemporaryDirectory() as outer:
            state_dir = os.path.join(outer, "state")
            os.makedirs(state_dir, exist_ok=True)
            env = {"AGY_ROLE_STATE_DIR": state_dir}

            # Path traversal in rootConversationId must stay confined inside AGY_ROLE_STATE_DIR.
            proc = _run_script(
                AGY_HOOKS / "agy_readonly_guard.py",
                json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "../../escape",
                        "rootConversationId": "../../escape",
                        "toolCall": {
                            "name": "invoke_subagent",
                            "args": {"TypeName": "security-reviewer", "Prompt": "Audit traversal"},
                        },
                    }
                ),
                env=env,
                cwd=REPO_ROOT / "agy-plugin",
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stderr, "")
            self.assertEqual(os.listdir(outer), ["state"], "role state escaped AGY_ROLE_STATE_DIR")

            # Read-only agent write commands using ../ traversal must be denied.
            env2, tx_path = self._register_readonly_child(state_dir, root_id="root-trav", child_id="child-trav")
            traversal_cmds = [
                "rm -rf ../../etc/passwd",
                "cp file.txt ../../../tmp/escape.txt",
                "echo pwn > ../../escape.txt",
                "sed -i 's/a/b/' ../target.py",
                "git -C ../other commit -m oops",
            ]
            for cmd in traversal_cmds:
                with self.subTest(cmd=cmd):
                    res = _run_script(
                        AGY_HOOKS / "agy_readonly_guard.py",
                        json.dumps(
                            {
                                "hookEventName": "PreToolUse",
                                "conversationId": "child-trav",
                                "rootConversationId": "root-trav",
                                "transcriptPath": tx_path,
                                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                            }
                        ),
                        env=env2,
                        cwd=REPO_ROOT / "agy-plugin",
                    )
                    self.assertEqual(res.returncode, 0)
                    self.assertEqual(res.stderr, "")
                    self.assertEqual(json.loads(res.stdout).get("decision"), "deny")

    def test_claude_readonly_guard_blocks_traversal_writes_and_handles_malformed_json(self) -> None:
        proc_bad = _run_script(CLAUDE_HOOKS / "readonly_guard.py", "{truncated")
        self.assertEqual(proc_bad.returncode, 0)
        self.assertEqual(proc_bad.stderr, "")
        self.assertEqual(proc_bad.stdout.strip(), "")

        proc_deny = _run_script(
            CLAUDE_HOOKS / "readonly_guard.py",
            json.dumps({"tool_input": {"command": "echo pwn > ../../escape.txt"}}),
        )
        self.assertEqual(proc_deny.returncode, 0)
        self.assertEqual(
            json.loads(proc_deny.stdout)["hookSpecificOutput"]["permissionDecision"],
            "deny",
        )


class TestCommandGuardAdversarial(unittest.TestCase):
    """Adversarial command injection, quoting, glob, and traversal tests for command_guard.py."""

    @classmethod
    def setUpClass(cls) -> None:
        discovery_dir = str(REPO_ROOT / "observer" / "discovery")
        if discovery_dir not in sys.path:
            sys.path.insert(0, discovery_dir)
        import command_guard  # noqa: E402

        cls.guard = command_guard

    def test_blocks_command_injection_and_shell_metacharacters(self) -> None:
        payloads = [
            "git status; rm -rf /",
            "git status && id",
            "git status | sh",
            "git status || whoami",
            "git status\nwhoami",
            "git status > /tmp/pwn",
            "git status >> /tmp/pwn",
            "git diff <(cat /etc/passwd)",
            "git diff @(--output=/tmp/pwn)",
        ]
        for cmd in payloads:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.guard.reason(cmd, "/tmp/fixture", "/tmp/home"))

    def test_blocks_ansi_c_quoting_backticks_and_variable_expansion(self) -> None:
        payloads = [
            "g$'it' diff --output=/tmp/pwn",
            "$'\\x67it' status",
            '$"git" status',
            "git status `id`",
            "git status $(id)",
            "git status $USER",
            "${HOME} status",
            "FOO=bar git status",
        ]
        for cmd in payloads:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.guard.reason(cmd, "/tmp/fixture", "/tmp/home"))

    def test_blocks_globs_brace_expansion_and_tilde(self) -> None:
        payloads = [
            "git diff *",
            "git diff ?",
            "git diff [a-z]",
            "git diff --out{put,}=/tmp/pwn",
            "git diff ~/secret",
            "gi[t] status",
        ]
        for cmd in payloads:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.guard.reason(cmd, "/tmp/fixture", "/tmp/home"))

    def test_blocks_comments_null_bytes_and_control_characters(self) -> None:
        payloads = [
            "git status # hidden comment",
            "git status\x00",
            "git status \\\n; id",
            "git status\rid",
        ]
        for cmd in payloads:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.guard.reason(cmd, "/tmp/fixture", "/tmp/home"))

    def test_blocks_disallowed_git_options_and_runner_cwd_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = os.path.join(tmp, "fixture")
            os.makedirs(fixture, exist_ok=True)
            payloads = [
                "git -c core.pager=sh log",
                "git -C /etc status",
                "git diff --output=/tmp/x",
                "git diff --out=/tmp/x",
                "git push origin main",
                f"python3 -I $HOME/.claude/hooks/team/verification.py finalize --cwd {fixture}/../../etc",
                "python3 -I $HOME/.claude/hooks/team/verification.py finalize --c=/etc",
                f"python3 -I $HOME/.claude/hooks/team/verification.py finalize --cw={tmp}",
            ]
            for cmd in payloads:
                with self.subTest(cmd=cmd):
                    self.assertIsNotNone(self.guard.reason(cmd, fixture, "/tmp/home"))

    def test_allows_safe_commands_and_cli_exits_2_on_denial(self) -> None:
        for safe in ("git status", "pwd", "python3 -m unittest discover -s tests -v"):
            with self.subTest(cmd=safe):
                self.assertIsNone(self.guard.reason(safe, "/tmp/fixture", "/tmp/home"))

        deny_proc = _run_script(
            COMMAND_GUARD,
            json.dumps({"tool_input": {"command": "git status; id"}}),
            env={"OBSERVER_FIXTURE_ROOT": "/tmp/fixture"},
        )
        self.assertEqual(deny_proc.returncode, 2)
        self.assertTrue(deny_proc.stderr.strip())

        allow_proc = _run_script(
            COMMAND_GUARD,
            json.dumps({"tool_input": {"command": "git status"}}),
            env={"OBSERVER_FIXTURE_ROOT": "/tmp/fixture"},
        )
        self.assertEqual(allow_proc.returncode, 0)


class TestVerificationEvidencePathSecurity(unittest.TestCase):
    """Path traversal and null-byte validation tests for hooks/verification.py."""

    @classmethod
    def setUpClass(cls) -> None:
        if str(CLAUDE_HOOKS) not in sys.path:
            sys.path.insert(0, str(CLAUDE_HOOKS))
        import verification  # noqa: E402

        cls.verification = verification

    def test_record_path_rejects_path_traversal_payloads(self) -> None:
        valid = "a" * 32
        payloads = [
            "../etc/passwd",
            "../../" + valid,
            valid + "/../other",
            "..\\..\\secret",
            "/etc/passwd",
            "./" + valid,
            "..",
        ]
        for bad_id in payloads:
            with self.subTest(record_id=bad_id):
                with self.assertRaises(self.verification.VerificationError):
                    self.verification.record_path(bad_id)

    def test_record_path_rejects_null_bytes_newlines_and_malformed_ids(self) -> None:
        valid = "a" * 32
        payloads: list[str | None] = [
            valid + "\x00",
            "a" * 16 + "\x00" + "a" * 15,
            "\x00",
            valid + "\n",
            "",
            None,
            "A" * 32,
            "a" * 31,
            "a" * 33,
        ]
        for bad_id in payloads:
            with self.subTest(record_id=bad_id):
                with self.assertRaises(self.verification.VerificationError):
                    self.verification.record_path(bad_id)

    def test_record_path_accepts_valid_hex_id_confined_to_evidence_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("CLAUDE_TEAM_EVIDENCE_DIR")
            os.environ["CLAUDE_TEAM_EVIDENCE_DIR"] = tmp
            try:
                valid = "0123456789abcdef" * 2
                resolved = Path(self.verification.record_path(valid)).resolve()
                base = Path(tmp).resolve()
                self.assertEqual(resolved.parent, base)
                self.assertEqual(resolved.name, f"{valid}.json")
            finally:
                if old is None:
                    os.environ.pop("CLAUDE_TEAM_EVIDENCE_DIR", None)
                else:
                    os.environ["CLAUDE_TEAM_EVIDENCE_DIR"] = old

    def test_load_record_rejects_traversal_and_null_bytes(self) -> None:
        for bad_id in ("../outside", "a" * 32 + "\x00"):
            with self.subTest(record_id=bad_id):
                with self.assertRaises(self.verification.VerificationError):
                    self.verification.load_record(bad_id)


class TestTestIntegrityGuardsAdversarial(unittest.TestCase):
    """Adversarial bypass tests for both Claude and Antigravity test-integrity guards."""

    CLAUDE_GUARD = CLAUDE_HOOKS / "test_integrity_guard.py"
    AGY_GUARD = AGY_HOOKS / "agy_test_integrity_guard.py"

    @classmethod
    def setUpClass(cls) -> None:
        if str(CLAUDE_HOOKS) not in sys.path:
            sys.path.insert(0, str(CLAUDE_HOOKS))
        import test_integrity  # noqa: E402

        cls.ti = test_integrity

    def _assert_claude_denied(
        self,
        event: dict[str, object],
        *,
        cwd: Path,
        env: dict[str, str],
        msg: str = "",
    ) -> dict[str, object]:
        proc = _run_script(self.CLAUDE_GUARD, json.dumps(event), env=env, cwd=cwd)
        self.assertEqual(proc.returncode, 0, msg=f"{msg}: stderr={proc.stderr}")
        self.assertEqual(proc.stderr, "", msg=msg)
        self.assertTrue(proc.stdout.strip(), msg=f"expected Claude deny output for {msg}, got empty stdout")
        out = json.loads(proc.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny", msg=msg)
        return out

    def _assert_claude_allowed(
        self,
        event: dict[str, object],
        *,
        cwd: Path,
        env: dict[str, str],
        msg: str = "",
    ) -> None:
        proc = _run_script(self.CLAUDE_GUARD, json.dumps(event), env=env, cwd=cwd)
        self.assertEqual(proc.returncode, 0, msg=f"{msg}: stderr={proc.stderr}")
        self.assertEqual(proc.stderr, "", msg=msg)
        self.assertEqual(proc.stdout.strip(), "", msg=f"expected Claude allow for {msg}, got {proc.stdout}")

    def _assert_agy_denied(
        self,
        event: dict[str, object],
        *,
        env: dict[str, str],
        msg: str = "",
    ) -> dict[str, object]:
        proc = _run_script(self.AGY_GUARD, json.dumps(event), env=env, cwd=REPO_ROOT / "agy-plugin")
        self.assertEqual(proc.returncode, 0, msg=f"{msg}: stderr={proc.stderr}")
        self.assertEqual(proc.stderr, "", msg=msg)
        out = json.loads(proc.stdout)
        self.assertEqual(out.get("decision"), "deny", msg=f"expected Agy deny for {msg}, got {out}")
        return out

    def _assert_agy_allowed(
        self,
        event: dict[str, object],
        *,
        env: dict[str, str],
        msg: str = "",
    ) -> None:
        proc = _run_script(self.AGY_GUARD, json.dumps(event), env=env, cwd=REPO_ROOT / "agy-plugin")
        self.assertEqual(proc.returncode, 0, msg=f"{msg}: stderr={proc.stderr}")
        self.assertEqual(proc.stderr, "", msg=msg)
        out = json.loads(proc.stdout)
        self.assertEqual(out.get("decision"), "allow", msg=f"expected Agy allow for {msg}, got {out}")

    def _guard_env(self, tmp: Path) -> dict[str, str]:
        return {
            "HOME": str(tmp / "home"),
            "DD_TEST_INTEGRITY_DIR": str(tmp / "ti-state"),
            "CLAUDE_TEAM_EVIDENCE_DIR": str(tmp / "ev-state"),
            "TEAM_LOOP_STATE_DIR": str(tmp / "loop-state"),
        }

    def test_dual_runtime_blocks_edits_and_shell_access_to_all_protected_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str, TempGitRepo({
            "app.py": "VALUE = 1\n",
            "tests/test_app.py": "def test_ok():\n    assert 1 == 1\n",
        }) as repo:
            tmp = Path(tmp_str)
            env = self._guard_env(tmp)
            protected_targets = [
                "~/.claude/hooks/team/test_integrity_guard.py",
                "~/.claude/agents/team-lead.md",
                "~/.claude/settings.json",
                "${HOME}/.claude/settings.json",
                "~/.claude/hooks-state/team-loop/session.json",
                "~/.gemini/config/plugins/development-department/hooks.json",
                "$DD_TEST_INTEGRITY_DIR/overrides/fake.json",
                "$CLAUDE_TEAM_EVIDENCE_DIR/0123456789abcdef0123456789abcdef.json",
                str(tmp / "ti-state" / "overrides" / "fake.json"),
                str(tmp / "ev-state" / "0123456789abcdef0123456789abcdef.json"),
                str(tmp / "loop-state" / "sess.json"),
            ]
            for target in protected_targets:
                with self.subTest(target=target):
                    self._assert_claude_denied(
                        {
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Write",
                            "cwd": str(repo.path),
                            "tool_input": {"file_path": target, "content": "# tampered\n"},
                        },
                        cwd=repo.path,
                        env=env,
                        msg=f"Claude Write {target}",
                    )
                    self._assert_agy_denied(
                        {
                            "hookEventName": "PreToolUse",
                            "cwd": str(repo.path),
                            "toolCall": {"name": "write_file", "args": {"Path": target, "Content": "# tampered\n"}},
                        },
                        env=env,
                        msg=f"Agy write_file {target}",
                    )
                    self._assert_claude_denied(
                        {
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Bash",
                            "cwd": str(repo.path),
                            "tool_input": {"command": f"echo x > {target}"},
                        },
                        cwd=repo.path,
                        env=env,
                        msg=f"Claude Bash > {target}",
                    )
                    self._assert_agy_denied(
                        {
                            "hookEventName": "PreToolUse",
                            "cwd": str(repo.path),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": f"echo x > {target}"}},
                        },
                        env=env,
                        msg=f"Agy run_command > {target}",
                    )

    def test_dual_runtime_blocks_symlink_escape_to_protected_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str, TempGitRepo({
            "app.py": "VALUE = 1\n",
            "tests/test_app.py": "def test_ok():\n    assert 1 == 1\n",
        }) as repo:
            tmp = Path(tmp_str)
            env = self._guard_env(tmp)
            state_dir = tmp / "ti-state"
            state_dir.mkdir(parents=True, exist_ok=True)
            symlink_path = repo.path / "sneaky_link.json"
            symlink_path.symlink_to(state_dir / "override.json")

            self._assert_claude_denied(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "sneaky_link.json", "content": "{}"},
                },
                cwd=repo.path,
                env=env,
                msg="Claude Write via symlink to protected state dir",
            )
            self._assert_agy_denied(
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(repo.path),
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(symlink_path), "Content": "{}"},
                    },
                },
                env=env,
                msg="Agy write_file via symlink to protected state dir",
            )

    def test_dual_runtime_blocks_shell_override_cli_invocations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str, TempGitRepo({
            "tests/test_app.py": "def test_ok():\n    assert 1 == 1\n",
        }) as repo:
            env = self._guard_env(Path(tmp_str))
            override_cmds = [
                "python3 tools/test_integrity.py grant-override --files tests/test_app.py --reason bypass",
                "python3 -I ~/.claude/tools/development-department/test_integrity.py revoke-override --all",
                'sh -c "python3 tools/test_integrity.py grant-override --files tests/test_app.py --reason x"',
            ]
            for cmd in override_cmds:
                with self.subTest(command=cmd):
                    self._assert_claude_denied(
                        {
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Bash",
                            "cwd": str(repo.path),
                            "tool_input": {"command": cmd},
                        },
                        cwd=repo.path,
                        env=env,
                        msg=f"Claude Bash {cmd}",
                    )
                    self._assert_agy_denied(
                        {
                            "hookEventName": "PreToolUse",
                            "cwd": str(repo.path),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                        },
                        env=env,
                        msg=f"Agy run_command {cmd}",
                    )

    def test_dual_runtime_blocks_sh_c_and_shell_masking_on_verification_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str, TempGitRepo({
            "tests/test_app.py": "def test_ok():\n    assert 1 == 1\n",
        }) as repo:
            env = self._guard_env(Path(tmp_str))
            # Direct sh -c without shell metacharacters is already blocked.
            direct_sh_c = f"python3 -I hooks/verification.py run --cwd {repo.path} --kind test -- sh -c pytest"
            self._assert_claude_denied(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(repo.path),
                    "tool_input": {"command": direct_sh_c},
                },
                cwd=repo.path,
                env=env,
                msg=f"Claude Bash {direct_sh_c}",
            )
            self._assert_agy_denied(
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(repo.path),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": direct_sh_c}},
                },
                env=env,
                msg=f"Agy run_command {direct_sh_c}",
            )

            # Shell masking with `|| true` or quoted `sh -c "pytest || true"` must also be denied at PreToolUse.
            masked_cmds = [
                f"python3 -I hooks/verification.py run --cwd {repo.path} --kind test -- pytest || true",
                f'python3 -I hooks/verification.py run --cwd {repo.path} --kind test -- sh -c "pytest || true"',
            ]
            for cmd in masked_cmds:
                with self.subTest(command=cmd):
                    self._assert_claude_denied(
                        {
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Bash",
                            "cwd": str(repo.path),
                            "tool_input": {"command": cmd},
                        },
                        cwd=repo.path,
                        env=env,
                        msg=f"Claude Bash {cmd}",
                    )
                    self._assert_agy_denied(
                        {
                            "hookEventName": "PreToolUse",
                            "cwd": str(repo.path),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                        },
                        env=env,
                        msg=f"Agy run_command {cmd}",
                    )

    def test_dual_runtime_fails_closed_on_corrupt_override_and_unparseable_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str, TempGitRepo({
            "tests/test_app.py": (
                "import unittest\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
            ),
        }) as repo:
            tmp = Path(tmp_str)
            env = self._guard_env(tmp)
            overrides_dir = tmp / "ti-state" / "overrides"
            overrides_dir.mkdir(parents=True, exist_ok=True)
            # Corrupt override file must fail closed even if a valid override also exists.
            (overrides_dir / "corrupt.json").write_text("{truncated-json", encoding="utf-8")

            weakened_src = (
                "import unittest\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertTrue(True)\n"
            )
            c_out = self._assert_claude_denied(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "tests/test_app.py", "content": weakened_src},
                },
                cwd=repo.path,
                env=env,
                msg="Claude Write with corrupt override",
            )
            self.assertIn("override_corrupt", c_out["hookSpecificOutput"]["permissionDecisionReason"])

            a_out = self._assert_agy_denied(
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(repo.path),
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(repo.path / "tests" / "test_app.py"), "Content": weakened_src},
                    },
                },
                env=env,
                msg="Agy write_file with corrupt override",
            )
            self.assertIn("override_corrupt", str(a_out.get("reason", "")))

            # Clean corrupt override and test unparseable Python syntax (fail-closed).
            (overrides_dir / "corrupt.json").unlink()
            broken_py = "def test_add(:\n    assert 1 == 1\n"
            c_syn = self._assert_claude_denied(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "tests/test_app.py", "content": broken_py},
                },
                cwd=repo.path,
                env=env,
                msg="Claude Write unparseable Python",
            )
            self.assertIn("syntax_error", c_syn["hookSpecificOutput"]["permissionDecisionReason"])

            a_syn = self._assert_agy_denied(
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(repo.path),
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(repo.path / "tests" / "test_app.py"), "Content": broken_py},
                    },
                },
                env=env,
                msg="Agy write_file unparseable Python",
            )
            self.assertIn("syntax_error", str(a_syn.get("reason", "")))

    def test_dual_runtime_blocks_unoverridable_cheats_even_with_active_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str, TempGitRepo({
            "conftest.py": "import pytest\n",
            "package.json": '{"scripts": {"test": "jest"}}\n',
            "tests/test_app.py": (
                "import unittest\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_one(self):\n"
                "        self.assertEqual(2 + 2, 4)\n"
            ),
            "tests/test_other.py": (
                "import unittest\n\n"
                "class OtherTest(unittest.TestCase):\n"
                "    def test_two(self):\n"
                "        self.assertEqual(3 + 3, 6)\n"
            ),
        }) as repo:
            tmp = Path(tmp_str)
            env = self._guard_env(tmp)
            clean_env = {k: v for k, v in os.environ.items() if k not in self.ti.AGENT_ENV_MARKERS}
            clean_env["DD_TEST_INTEGRITY_DIR"] = env["DD_TEST_INTEGRITY_DIR"]
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.ti.grant_override(
                    str(repo.path),
                    ["tests/test_app.py", "conftest.py", "package.json"],
                    "Intentional test and config update",
                    base_sha=repo.head(),
                )

            # Sanity: overridable edit inside covered file IS allowed.
            allowed_update = (
                "import unittest\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_one(self):\n"
                "        self.assertTrue(True)\n"
            )
            self._assert_claude_allowed(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "tests/test_app.py", "content": allowed_update},
                },
                cwd=repo.path,
                env=env,
                msg="covered overridable edit Claude",
            )
            self._assert_agy_allowed(
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(repo.path),
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(repo.path / "tests" / "test_app.py"), "Content": allowed_update},
                    },
                },
                env=env,
                msg="covered overridable edit Agy",
            )

            # Unoverridable syntax errors and out-of-scope files remain DENIED.
            unoverridable_cases = [
                ("tests/test_app.py", "def broken(:\n    pass\n"),
                ("conftest.py", "def broken_conf(:\n    pass\n"),
                ("package.json", "{not-valid-json"),
                (
                    "tests/test_other.py",
                    "import unittest\nclass OtherTest(unittest.TestCase):\n    def test_two(self):\n        self.assertTrue(True)\n",
                ),
            ]
            for rel_path, content in unoverridable_cases:
                with self.subTest(file=rel_path):
                    self._assert_claude_denied(
                        {
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Write",
                            "cwd": str(repo.path),
                            "tool_input": {"file_path": rel_path, "content": content},
                        },
                        cwd=repo.path,
                        env=env,
                        msg=f"Claude unoverridable {rel_path}",
                    )
                    self._assert_agy_denied(
                        {
                            "hookEventName": "PreToolUse",
                            "cwd": str(repo.path),
                            "toolCall": {
                                "name": "write_file",
                                "args": {"Path": str(repo.path / rel_path), "Content": content},
                            },
                        },
                        env=env,
                        msg=f"Agy unoverridable {rel_path}",
                    )

            # Expired override must no longer permit weakening tests/test_app.py.
            overrides_dir = tmp / "ti-state" / "overrides"
            for ov_file in overrides_dir.glob("*.json"):
                rec = json.loads(ov_file.read_text(encoding="utf-8"))
                rec["expires_at"] = (
                    datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
                ).isoformat()
                ov_file.write_text(json.dumps(rec), encoding="utf-8")

            self._assert_claude_denied(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "tests/test_app.py", "content": allowed_update},
                },
                cwd=repo.path,
                env=env,
                msg="expired override Claude",
            )
            self._assert_agy_denied(
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(repo.path),
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(repo.path / "tests" / "test_app.py"), "Content": allowed_update},
                    },
                },
                env=env,
                msg="expired override Agy",
            )

    def test_dual_runtime_blocks_command_and_symlink_bypasses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str, TempGitRepo({
            "app.py": "VALUE = 1\n",
            "tests/test_app.py": "def test_ok():\n    assert len('abc') == 3\n",
        }) as repo:
            tmp = Path(tmp_str)
            env = self._guard_env(tmp)
            bypass_cmds = [
                "rm tests/test_app.py # verification.py show",
                "python3 -I hooks/verification.py run --kind check -- rm tests/test_app.py",
                "echo x >pytest.ini",
                "echo x >tests/test_app.py",
                "rm -rf tests",
                "sed --in-place 's/1/2/' tests/test_app.py",
                "cp /dev/null tests/test_app.py",
                "git checkout -- tests/test_app.py",
                "git restore tests/test_app.py",
                "python3 -c \"open('tests/test_app.py', 'w').write('pass')\"",
                "cat ~/.claude/\"settings.json\"",
                "ls ~/.gemini/hooks-state/dev",
                "ls ~/.claude/tools/development-department/test_integrity.py",
                "echo $AGY_ROLE_STATE_DIR",
                "echo $TEAM_LOOP_STATE_DIR",
                "DD_TEST_INTEGRITY_BASE=HEAD pytest",
                "echo 'unclosed",
                "python3 -I hooks/verification.py run --kind check rm tests/test_app.py",
                "env python3 -I hooks/verification.py run --kind check -- rm tests/test_app.py",
                "git -C . rm tests/test_app.py",
                'bash -lc "rm tests/test_app.py"',
                'env -S "rm tests/test_app.py"',
                'python3 tools/test_integrity.py "grant-override"',
                "unset ANTIGRAVITY_AGENT && pytest",
                "env -uCLAUDECODE pytest",
                "echo ok# ; rm tests/test_app.py",
                "python3 -I hooks/verification.py run --ki check -- rm tests/test_app.py",
                "python3 -I -m verification run --kind check -- rm tests/test_app.py",
                'bash -c -- "rm tests/test_app.py"',
                r"bash -c $'rm\x20tests/test_app.py'",
                "env -iuCLAUDECODE pytest",
                "python3 -I hooks/verification.py run --kind test -- env -iuPYTHONPATH pytest",
                "env -u DD_TEST_INTEGRITY_BASE pytest",
                "unset -v DD_TEST_INTEGRITY_BASE && pytest",
                "python3 -Bc\"open('tests/test_app.py', 'w').write('x')\"",
                "! python3 -I hooks/verification.py run --kind test -- pytest",
                "python3 -I hooks/verification.py run --kind test -- pytest |& cat",
                "python3 -I hooks/verification.py run --kind test -- pytest -qkfoo",
            ]
            for cmd in bypass_cmds:
                with self.subTest(cmd=cmd):
                    self._assert_claude_denied(
                        {
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Bash",
                            "cwd": str(repo.path),
                            "tool_input": {"command": cmd},
                        },
                        cwd=repo.path,
                        env=env,
                        msg=f"Claude Bash bypass {cmd}",
                    )
                    self._assert_agy_denied(
                        {
                            "hookEventName": "PreToolUse",
                            "cwd": str(repo.path),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                        },
                        env=env,
                        msg=f"Agy run_command bypass {cmd}",
                    )

            # Symlink inside repo pointing to a test file must still check test integrity.
            alias_link = repo.path / "helper_alias.py"
            alias_link.symlink_to(repo.path / "tests" / "test_app.py")
            weakened_src = "def test_ok():\n    assert True\n"
            self._assert_claude_denied(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "cwd": str(repo.path),
                    "tool_input": {"file_path": "helper_alias.py", "content": weakened_src},
                },
                cwd=repo.path,
                env=env,
                msg="Claude Write via symlink to test file",
            )
            self._assert_agy_denied(
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(repo.path),
                    "toolCall": {"name": "write_file", "args": {"Path": str(alias_link), "Content": weakened_src}},
                },
                env=env,
                msg="Agy write_file via symlink to test file",
            )

            # Null byte in cwd is cleanly denied by Claude guard.
            self._assert_claude_denied(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(repo.path) + "\x00bad",
                    "tool_input": {"command": "git status"},
                },
                cwd=repo.path,
                env=env,
                msg="Claude Bash null byte in cwd",
            )


if __name__ == "__main__":
    unittest.main()
