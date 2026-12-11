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
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
CLAUDE_HOOKS = REPO_ROOT / "hooks"
AGY_HOOKS = REPO_ROOT / "agy-plugin" / "hooks"
COMMAND_GUARD = REPO_ROOT / "observer" / "discovery" / "command_guard.py"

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


if __name__ == "__main__":
    unittest.main()
