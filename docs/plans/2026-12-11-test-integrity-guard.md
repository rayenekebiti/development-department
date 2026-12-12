# Test Integrity Guard & Weakening Detector

Base SHA: `52e6082ab8e0336756df8453c8981c462ba8b552`
Branch: `feat/test-integrity-guard`

## Goal

Build a Python 3 standard-library test-integrity system across Claude Code hooks, Antigravity (`agy-plugin`) hooks, `hooks/verification.py`, and a standalone CLI (`tools/test_integrity.py`) that blocks test cheating in real time (`PreToolUse`), validates genuine test execution, and detects weakened tests across repository diffs at `SubagentStop` and `finalize` unless authorized by an out-of-band operator override.

## Architectural Invariants

- **Stdlib-only Python 3.10+ (`pyproject.toml`):** Zero third-party dependencies in `hooks/`, `agy-plugin/hooks/`, and `tools/`, runnable under `python3 -B -I` and compliant with `tools/lint_repo.py` (`PY001`, `PY101`, `PY102`, `JSON001/002`, `ruff` `E4/E7/E9/F`) and `tests/test_security.py` (`scan_ast_source`: no `eval`, `exec`, `pickle`, `os.system`, `subprocess(..., shell=True)`).
- **`PreToolUse` latency budget:** Both `hooks/test_integrity_guard.py` and `agy-plugin/hooks/agy_test_integrity_guard.py` must stay below `PRETOOL_BUDGET_MS = 150.0` ms p95 cold-subprocess (`tests/test_performance.py`) via minimal top-level imports and fast-path exits when a tool call does not touch test files, test configs, test commands, or protected hook/state paths.
- **Fail-closed integrity semantics:** Corrupt override files, unparseable modified Python test files, missing/unreadable `git` baselines, unrecognized zero-test summaries, or unverified test-runner masking always deny or fail validation (never silently pass).
- **Backward compatibility with `tools/dev_check.py` and existing tests:** Preserve `dev_check.STAGES` and `dev_check.FAST_STAGES` (`tests/test_dev_check.py`) so `dev_check.py --stage unit` auto-discovers new `tests/test_test_integrity*.py` suites. Preserve `verification.run_check` / `finalize` behavior for synthetic test repos that contain no test files (`tests/test_verification.py`, `tests/test_agy_hooks.py`, `tests/test_integration_e2e.py`).

## Out of Scope

- External parser binaries or third-party AST dependencies (e.g., `tree-sitter`, `babel`, `semgrep`).
- Replacing OS/container filesystem isolation (`sandbox/` remains the hard security boundary; hooks remain strong guardrails).
- Modifying `tools/dev_check.py` stage tuples (`STAGES` / `FAST_STAGES`) or altering existing external acceptance-test hooks.
- Adding UI components (`frontend-ux`) or auth/payment logic (`auth-payments`).

## Flow

```mermaid
flowchart LR
    classDef changed stroke-width:3px
    AgentTool["Edit / Write / Bash / run_command"] --> PreGuard["test_integrity_guard / agy_test_integrity_guard NEW"]
    PreGuard --> Core["hooks/test_integrity.py NEW"]
    OpCLI["tools/test_integrity.py check &amp; grant-override NEW"] --> Core
    Overrides["$DD_TEST_INTEGRITY_DIR overrides NEW"] --> Core
    TestRun["verification.py run_check():::changed"] --> Core
    Core --> SubGate["evidence_gate / agy_evidence_gate:::changed"]
    Core --> Finalize["verification.py finalize() &amp; validate_final_message():::changed"]
    Finalize --> Loop["team_loop.py / agy_team_loop.py"]
```

## Acceptance Criteria

1. **Given** an agent attempts to write or edit any installed hook, agent, settings, evidence, loop-state, or override-state path (`~/.claude/hooks/`, `~/.claude/agents/`, `~/.claude/settings.json`, `~/.claude/hooks-state/`, `~/.gemini/config/plugins/development-department/`, `$DD_TEST_INTEGRITY_DIR`, `$CLAUDE_TEAM_EVIDENCE_DIR`) or invoke `grant-override`/`revoke-override` via shell, **when** `PreToolUse` runs (`test_integrity_guard.py` or `agy_test_integrity_guard.py`), **then** the tool call is denied immediately.
2. **Given** a Python (`unittest`, `pytest`) or JS/TS/Go/Rust test file or test config (`pyproject.toml`, `pytest.ini`, `conftest.py`, `jest.config.*`, `vitest.config.*`, `playwright.config.*`, `package.json` test scripts), **when** an agent edits it to introduce skip/xfail/ignore/`.only` markers, vacuous `assert True` bodies, reduced assertions, broad `except ...: pass` blocks, or test exclusions without an active override for that file, **then** `PreToolUse` denies the edit immediately (or fails closed if the edited Python file has a syntax error).
3. **Given** an agent adds new passing tests or strengthens existing assertions without weakening or skipping existing tests, **when** `PreToolUse` and `SubagentStop` run, **then** the edit and stop checks allow the work.
4. **Given** a repository containing test files, **when** `verification.py run --kind test -- <cmd>` is called with a trivial non-test command (`true`, `echo ok`, inline `-c` stub), shell masking (`|| true`, `sh -c`), or test-filtering/skipping flags (`-k`, `--ignore`, `--deselect`, `--skip`, `--passWithNoTests`, `-t`, `-run`), **then** `run_check` raises `VerificationError` (exit code `2`) and records no passing evidence; and if a runner reports `0` tests ran or `>0` skipped/xfailed tests, `validate_checks` rejects the evidence.
5. **Given** a repository with multiple test files and an `EVIDENCE` ID produced from a single-file subset run, **when** `verification.py finalize` runs, **then** `finalize` rejects it until an unfiltered full-suite test `EVIDENCE` ID is supplied.
6. **Given** an agent commits or leaves uncommitted edits that weaken/delete existing tests (e.g., lowered assertion specificity, removed tests, or mocked-out system-under-test across a branch diff), **when** `evidence_gate`, `verification.py finalize`, `team_loop` / `agy_team_loop`, or `tools/test_integrity.py check` evaluates the diff against `BASE`, **then** completion is blocked with exact `file:line` findings.
7. **Given** an intentional spec/test update is authorized by the operator running `tools/test_integrity.py grant-override` from an interactive TTY outside agent tools, **when** the bound `project_id`, `base_sha`, and explicit `files` match and no unoverridable cheat exists, **then** the scoped diff check passes and reports the active override count.
8. **Given** cold-subprocess benchmark tests under `tests/test_performance.py`, **when** `test_integrity_guard.py` and `agy_test_integrity_guard.py` run on non-test allow paths, **then** their p95 latency stays at or below `150.0ms * DD_PERF_MULTIPLIER`.

## Implementation Steps (Ordered, One Commit Each)

### Step 1 — Core Test-Integrity Engine, Analyzers & Override Store
- **Owner:** `feature-builder`
- **Files:** NEW `hooks/test_integrity.py`, NEW `tests/test_test_integrity.py`
- **Key Interfaces / Signatures:**
  - `is_test_file(rel_path: str) -> bool`, `is_test_config_file(rel_path: str) -> bool`, `has_test_files(root: str) -> bool`
  - `analyze_python_test_diff(before_src: str, after_src: str, rel_path: str) -> list[dict]`
  - `analyze_multilang_test_diff(before_src: str, after_src: str, rel_path: str) -> list[dict]`
  - `check_diff(root: str, base_sha: str | None = None, *, include_overrides: bool = True) -> dict`
  - `validate_test_command(command: list[str], root: str) -> dict`, `parse_test_output(command: list[str], output: str, root: str) -> dict`
  - `protected_path_reason(text: str, *, allow_repo_source: bool = True) -> str | None`
  - `check_edit_intent(file_path: str, before_src: str, after_src: str, root: str | None = None) -> list[dict]`
  - `check_command_intent(command: str, root: str | None = None) -> str | None`
  - `record_subagent_base(agent_id: str, cwd: str, base_sha: str | None = None) -> str | None`, `resolve_subagent_base(agent_id: str, cwd: str) -> str | None`, `resolve_base_sha(root: str, explicit_base: str | None = None) -> str`
  - `override_dir() -> str`, `grant_override(...) -> dict`, `revoke_override(...) -> int`, `active_overrides(...) -> list[dict]`
- **Command:** `python3 -B -m unittest tests/test_test_integrity.py -v`

### Step 2 — Standalone CLI & Operator Override Tool
- **Owner:** `feature-builder`
- **Files:** NEW `tools/test_integrity.py`, NEW `tests/test_test_integrity_cli.py`
- **Key Interfaces / Signatures:**
  - `main(argv: list[str] | None = None) -> int`
  - Subcommands: `check`, `inspect-command`, `status`, `grant-override`, `revoke-override`
- **Command:** `python3 -B -m unittest tests/test_test_integrity_cli.py -v`

### Step 3 — Verification Runner, Evidence Gate & Team Loop Enforcement
- **Owner:** `feature-builder`
- **Files:** MODIFY `hooks/verification.py`, `hooks/evidence_gate.py`, `hooks/team_loop.py`, EXTEND `tests/test_verification.py`
- **Command:** `python3 -B -m unittest tests/test_verification.py -v`

### Step 4 — Claude Code `PreToolUse` & `SubagentStart` Guard + Settings Wiring
- **Owner:** `feature-builder` (parallelizable with Step 5 once Steps 1 & 3 are integrated)
- **Files:** NEW `hooks/test_integrity_guard.py`, MODIFY `settings/settings-snippet.json`, NEW `tests/test_test_integrity_guard.py`
- **Command:** `python3 -B -m unittest tests/test_test_integrity_guard.py -v`

### Step 5 — Antigravity (`agy-plugin`) Hook Adapter, Wiring & Installer
- **Owner:** `feature-builder` (parallelizable with Step 4 once Steps 1 & 3 are integrated)
- **Files:** NEW `agy-plugin/hooks/agy_test_integrity_guard.py`, MODIFY `agy-plugin/hooks.json`, `agy-plugin/hooks/agy_evidence_gate.py`, `agy-plugin/hooks/agy_role_tracker.py`, `install-agy.sh`, EXTEND `tests/test_agy_hooks.py`
- **Command:** `python3 -B -m unittest tests/test_agy_hooks.py -v`

### Step 6 — Agent Guidance & Documentation Updates
- **Owner:** `feature-builder`
- **Files:** MODIFY `agents/team-lead.md`, `agents/feature-builder.md`, `agents/test-writer.md`, `agents/code-reviewer.md`, `agy-plugin/agents/team-lead.md`, `agy-plugin/agents/feature-builder.md`, `agy-plugin/agents/test-writer.md`, `agy-plugin/agents/code-reviewer.md`, `README.md`
- **Command:** `python3 -B -m unittest tests/test_repository_contract.py -v`

### Step 7 — Adversarial Security, Dual-Runtime E2E & Performance Budget Coverage
- **Owner:** `test-writer`
- **Files:** MODIFY `tests/test_integration_e2e.py`, `tests/test_security.py`, `tests/test_performance.py`, `tests/test_repository_contract.py`
- **Command:** `python3 -B tools/dev_check.py --full`
