import ast
import json
from pathlib import Path
import re
import shlex
import stat
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _extract_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse simple key: value YAML frontmatter from a markdown file."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


def _iter_hook_commands(node: object) -> list[str]:
    """Recursively collect every command string from a hook config structure."""
    commands: list[str] = []
    if isinstance(node, dict):
        cmd = node.get("command")
        if isinstance(cmd, str):
            commands.append(cmd)
        for value in node.values():
            commands.extend(_iter_hook_commands(value))
    elif isinstance(node, list):
        for item in node:
            commands.extend(_iter_hook_commands(item))
    return commands


def _extract_installer_here_paths(script_text: str) -> list[str]:
    """Extract repo-relative paths referenced via $HERE in a shell installer."""
    pattern = re.compile(r'"\$HERE"(/[^\s";|&]+)|"\$HERE/([^"\s;|&\)]+)"([^\s";|&\)]*)')
    paths: list[str] = []
    for line in script_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for match in pattern.finditer(line):
            if match.group(1) is not None:
                rel = match.group(1).lstrip("/")
            else:
                rel = (match.group(2) + (match.group(3) or "")).lstrip("/")
            if rel:
                paths.append(rel)
    return paths


class RepositoryContract(unittest.TestCase):
    def test_every_delegated_agent_has_a_turn_bound(self):
        for path in (ROOT / "agents").glob("*.md"):
            if path.name != "team-lead.md":
                with self.subTest(agent=path.name):
                    self.assertIn("maxTurns:", path.read_text())

    def test_every_non_planner_agent_uses_a_worktree(self):
        for path in (ROOT / "agents").glob("*.md"):
            if path.name not in {"team-lead.md", "feature-planner.md"}:
                with self.subTest(agent=path.name):
                    self.assertIn("isolation: worktree", path.read_text())

    def test_worktrees_start_from_integrated_head(self):
        settings = json.loads((ROOT / "settings" / "settings-snippet.json").read_text())
        self.assertEqual(settings["worktree"]["baseRef"], "head")

    def test_container_has_no_host_credentials_or_docker_socket(self):
        compose = (ROOT / "sandbox" / "docker-compose.yml").read_text()
        self.assertIn("internal: true", compose)
        self.assertIn("cap_drop:", compose)
        self.assertIn("no-new-privileges:true", compose)
        self.assertIn("read_only: true", compose)
        self.assertNotIn("/var/run/docker.sock", compose)
        self.assertNotIn("/.ssh", compose)
        self.assertNotIn("/.aws", compose)
        self.assertNotIn("ANTHROPIC_API_KEY", compose)
        # The agent works in a fresh clone; the operator's checkout (and its .git) is never mounted.
        self.assertIn("${WORK_DIR:?", compose)
        self.assertNotIn("PROJECT_DIR", compose)

    def test_container_egress_is_allowlisted(self):
        squid = (ROOT / "sandbox" / "squid.conf").read_text()
        domains = (ROOT / "sandbox" / "allowed-domains.txt").read_text().splitlines()
        self.assertIn("http_access allow allowed_sites", squid)
        self.assertIn("http_access deny all", squid)
        self.assertIn(".anthropic.com", domains)

    def test_container_proxy_is_unprivileged_and_always_stopped(self):
        compose = (ROOT / "sandbox" / "docker-compose.yml").read_text()
        runner = (ROOT / "sandbox" / "run.sh").read_text()
        self.assertIn("user: proxy", compose)
        self.assertNotIn("/run:size=16m,mode=0755", compose)
        self.assertIn("trap cleanup EXIT", runner)
        self.assertIn("COMPOSE_PROJECT_NAME.lock", runner)
        self.assertIn("export AGENT_IMAGE=", runner)
        self.assertIn("down --remove-orphans", runner)
        self.assertIn("down --volumes --remove-orphans", runner)
        self.assertIn('if [ "$REPO_ROOT" != "$PROJECT_DIR" ]', runner)
        dockerfile = (ROOT / "sandbox" / "Dockerfile").read_text()
        self.assertNotIn("groupmod", dockerfile)
        self.assertNotIn("usermod", dockerfile)
        self.assertIn("tools /opt/development-department/tools", dockerfile)

    def test_lead_reviews_explicit_diffs_and_releases_worktrees(self):
        lead = (ROOT / "agents" / "team-lead.md").read_text()
        self.assertIn("BASE=$(git rev-parse HEAD)", lead)
        self.assertIn("git diff <base>...<integrated>", lead)
        self.assertIn("git worktree remove --force", lead)

    def test_claude_and_agy_agents_have_filename_parity(self):
        claude_agents = {p.name for p in (ROOT / "agents").glob("*.md")}
        agy_agents_dir = ROOT / "agy-plugin" / "agents"
        agy_agents = {p.name for p in agy_agents_dir.glob("*.md")}

        self.assertTrue(claude_agents, "Expected at least one agent in agents/")
        self.assertEqual(
            claude_agents,
            agy_agents,
            "agents/ and agy-plugin/agents/ must contain the exact same *.md filenames",
        )

        for path in sorted(agy_agents_dir.glob("*.md")):
            with self.subTest(agent=path.name):
                meta, body = _extract_frontmatter(path.read_text(encoding="utf-8"))
                self.assertTrue(meta, f"{path.name} is missing YAML frontmatter")
                self.assertEqual(meta.get("name"), path.stem)
                self.assertTrue(meta.get("description"), f"{path.name} needs a description")
                self.assertTrue(meta.get("tools"), f"{path.name} needs a tools list")
                self.assertTrue(body, f"{path.name} needs non-empty instructions body")
                if path.name == "team-lead.md":
                    self.assertEqual(meta.get("subagent"), "false")
                    self.assertEqual(meta.get("mainAgent"), "true")
                else:
                    self.assertEqual(meta.get("subagent"), "true")
                    self.assertEqual(meta.get("mainAgent"), "false")

    def test_agy_plugin_manifests_are_valid(self):
        plugin_dir = ROOT / "agy-plugin"

        plugin_json_path = plugin_dir / "plugin.json"
        self.assertTrue(plugin_json_path.is_file(), "agy-plugin/plugin.json must exist")
        plugin_meta = json.loads(plugin_json_path.read_text(encoding="utf-8"))
        self.assertIsInstance(plugin_meta, dict)
        for field in ("name", "displayName", "version", "description"):
            with self.subTest(manifest="plugin.json", field=field):
                self.assertIsInstance(plugin_meta.get(field), str)
                self.assertTrue(plugin_meta[field].strip())

        hooks_json_path = plugin_dir / "hooks.json"
        self.assertTrue(hooks_json_path.is_file(), "agy-plugin/hooks.json must exist")
        hooks_cfg = json.loads(hooks_json_path.read_text(encoding="utf-8"))
        self.assertIsInstance(hooks_cfg, dict)
        self.assertTrue(hooks_cfg, "agy-plugin/hooks.json must define at least one hook")
        for hook_name, events in hooks_cfg.items():
            with self.subTest(manifest="hooks.json", hook=hook_name):
                self.assertIsInstance(events, dict)
                self.assertTrue(events)
                self.assertTrue(_iter_hook_commands(events), f"{hook_name} has no command entries")

        rules_path = plugin_dir / "rules" / "AGENTS.md"
        self.assertTrue(rules_path.is_file(), "agy-plugin/rules/AGENTS.md must exist")
        rules_meta, rules_body = _extract_frontmatter(rules_path.read_text(encoding="utf-8"))
        self.assertTrue(rules_meta.get("trigger"), "agy-plugin/rules/AGENTS.md needs trigger frontmatter")
        self.assertTrue(rules_body, "agy-plugin/rules/AGENTS.md must have non-empty markdown content")

        mcp_config_path = plugin_dir / "mcp_config.json"
        if mcp_config_path.exists():
            mcp_cfg = json.loads(mcp_config_path.read_text(encoding="utf-8"))
            self.assertIsInstance(mcp_cfg, dict)

    def test_every_configured_hook_script_exists(self):
        script_re = re.compile(r"[^\s\"']+\.(?:py|sh)\b")

        # Claude runtime: settings/settings-snippet.json
        claude_settings = json.loads((ROOT / "settings" / "settings-snippet.json").read_text(encoding="utf-8"))
        claude_commands = _iter_hook_commands(claude_settings.get("hooks", {}))
        self.assertTrue(claude_commands, "settings/settings-snippet.json must configure hooks")
        claude_scripts_checked = 0
        for cmd in claude_commands:
            matches = script_re.findall(cmd)
            self.assertTrue(matches, f"Expected a .py/.sh script reference in Claude hook command: {cmd}")
            for raw_ref in matches:
                claude_scripts_checked += 1
                with self.subTest(runtime="claude", ref=raw_ref):
                    if "/hooks/team/" in raw_ref:
                        rel = raw_ref.split("/hooks/team/", 1)[1]
                        candidate = ROOT / "hooks" / rel
                    elif "/tools/development-department/" in raw_ref:
                        rel = raw_ref.split("/tools/development-department/", 1)[1]
                        candidate = ROOT / "tools" / rel
                    else:
                        candidate = ROOT / raw_ref.lstrip("./")
                    self.assertTrue(candidate.is_file(), f"Missing Claude hook script: {candidate}")
        self.assertGreater(claude_scripts_checked, 0)

        # Gemini/Antigravity runtime: agy-plugin/hooks.json
        agy_hooks = json.loads((ROOT / "agy-plugin" / "hooks.json").read_text(encoding="utf-8"))
        agy_commands = _iter_hook_commands(agy_hooks)
        self.assertTrue(agy_commands, "agy-plugin/hooks.json must configure hooks")
        agy_scripts_checked = 0
        for cmd in agy_commands:
            matches = script_re.findall(cmd)
            self.assertTrue(matches, f"Expected a .py/.sh script reference in Agy hook command: {cmd}")
            for raw_ref in matches:
                agy_scripts_checked += 1
                rel = raw_ref.lstrip("./")
                with self.subTest(runtime="agy", ref=raw_ref):
                    plugin_candidate = ROOT / "agy-plugin" / rel
                    shared_candidate = ROOT / rel
                    self.assertTrue(
                        plugin_candidate.is_file() or shared_candidate.is_file(),
                        f"Missing Agy hook script: expected {plugin_candidate} or {shared_candidate}",
                    )
        self.assertGreater(agy_scripts_checked, 0)

    def test_installers_reference_existing_files_and_hooks(self):
        for installer_name in ("install.sh", "install-agy.sh"):
            installer_path = ROOT / installer_name
            self.assertTrue(installer_path.is_file(), f"{installer_name} must exist")
            refs = _extract_installer_here_paths(installer_path.read_text(encoding="utf-8"))
            self.assertTrue(refs, f"Expected $HERE source path references in {installer_name}")
            for rel in refs:
                with self.subTest(installer=installer_name, source=rel):
                    if any(ch in rel for ch in ("*", "?", "[")):
                        matches = list(ROOT.glob(rel))
                        self.assertTrue(matches, f"{installer_name} glob matched nothing: {rel}")
                    else:
                        target = ROOT / rel
                        self.assertTrue(target.exists(), f"{installer_name} references missing path: {rel}")

    def test_sandbox_dockerfile_copy_sources_exist(self):
        compose_text = (ROOT / "sandbox" / "docker-compose.yml").read_text(encoding="utf-8")
        context_match = re.search(r"^\s*context:\s*(\S+)\s*$", compose_text, re.MULTILINE)
        self.assertIsNotNone(context_match, "sandbox/docker-compose.yml must declare build context")
        build_context = (ROOT / "sandbox" / context_match.group(1)).resolve()
        self.assertEqual(build_context, ROOT)

        dockerfile_text = (ROOT / "sandbox" / "Dockerfile").read_text(encoding="utf-8")
        copy_sources: list[str] = []
        for raw_line in dockerfile_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if not re.match(r"^COPY\s+", line, re.IGNORECASE):
                continue
            rest = re.sub(r"^COPY\s+", "", line, count=1, flags=re.IGNORECASE).strip()
            tokens = shlex.split(rest)
            skip_stage_copy = False
            positional: list[str] = []
            for tok in tokens:
                if tok.startswith("--from="):
                    skip_stage_copy = True
                    break
                if tok.startswith("--"):
                    continue
                positional.append(tok)
            if skip_stage_copy:
                continue
            self.assertGreaterEqual(len(positional), 2, f"Malformed COPY directive: {line}")
            copy_sources.extend(positional[:-1])

        self.assertTrue(copy_sources, "Expected at least one COPY directive in sandbox/Dockerfile")
        for src in copy_sources:
            with self.subTest(copy_source=src):
                if any(ch in src for ch in ("*", "?", "[")):
                    matches = list(build_context.glob(src))
                    self.assertTrue(matches, f"Dockerfile COPY glob matched nothing: {src}")
                else:
                    self.assertTrue(
                        (build_context / src).exists(),
                        f"Dockerfile COPY source does not exist in build context: {src}",
                    )

    @staticmethod
    def _frontmatter_value(path: Path, key: str) -> str | None:
        lines = path.read_text().splitlines()
        if not lines or lines[0].strip() != "---":
            return None
        prefix = f"{key}:"
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if line.startswith(prefix):
                return line.split(":", 1)[1].strip()
        return None

    def test_agy_agents_match_claude_model_tiers(self):
        tier_map = {"haiku": "flash_lite", "sonnet": "flash", "opus": "pro"}

        claude_agents = sorted((ROOT / "agents").glob("*.md"))
        self.assertTrue(claude_agents)
        for claude_path in claude_agents:
            with self.subTest(agent=claude_path.name):
                claude_model = self._frontmatter_value(claude_path, "model")
                self.assertIn(claude_model, tier_map)
                agy_path = ROOT / "agy-plugin" / "agents" / claude_path.name
                self.assertTrue(agy_path.is_file(), f"Missing {agy_path}")
                self.assertEqual(
                    self._frontmatter_value(agy_path, "model"),
                    tier_map[claude_model],
                )

    def test_agy_agents_declare_valid_effort(self):
        valid_efforts = {"none", "low", "medium", "high", "xhigh", "max"}
        low_effort_agents = {
            "team-lead.md",
            "codebase-scout.md",
            "boilerplate-renamer.md",
            "test-writer.md",
        }
        agy_agents = sorted((ROOT / "agy-plugin" / "agents").glob("*.md"))
        self.assertEqual(len(agy_agents), 10)
        for agy_path in agy_agents:
            with self.subTest(agent=agy_path.name):
                effort = self._frontmatter_value(agy_path, "effort")
                self.assertIn(effort, valid_efforts)
                expected = "low" if agy_path.name in low_effort_agents else "medium"
                self.assertEqual(effort, expected)

    def test_claude_settings_wires_test_integrity_guard_pretooluse_and_subagent_start(self):
        settings = json.loads((ROOT / "settings" / "settings-snippet.json").read_text(encoding="utf-8"))
        hooks = settings["hooks"]

        pretool_groups = hooks["PreToolUse"]
        guard_groups = [
            g for g in pretool_groups
            if any("test_integrity_guard.py" in h.get("command", "") for h in g.get("hooks", []))
        ]
        self.assertEqual(len(guard_groups), 1)
        matcher = guard_groups[0].get("matcher", "")
        for tool_name in ("Bash", "Edit", "MultiEdit", "Write", "NotebookEdit"):
            self.assertIn(tool_name, matcher)

        subagent_start_cmds = _iter_hook_commands(hooks["SubagentStart"])
        self.assertTrue(
            any(
                "test_integrity_guard.py" in cmd and "subagent-start" in cmd
                for cmd in subagent_start_cmds
            ),
            f"Expected test_integrity_guard.py subagent-start in SubagentStart: {subagent_start_cmds}",
        )

    def test_agy_hooks_and_installers_wire_test_integrity_system(self):
        agy_hooks = json.loads((ROOT / "agy-plugin" / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("test-integrity-guard", agy_hooks)
        pretool_groups = agy_hooks["test-integrity-guard"]["PreToolUse"]
        self.assertTrue(pretool_groups)
        matcher = pretool_groups[0].get("matcher", "")
        for tool_name in ("run_command", "edit_file", "write_file", "invoke_subagent", "mcp_.*"):
            self.assertIn(tool_name, matcher)
        cmds = _iter_hook_commands(pretool_groups)
        self.assertIn("python3 -I ./hooks/agy_test_integrity_guard.py", cmds)

        install_agy = (ROOT / "install-agy.sh").read_text(encoding="utf-8")
        self.assertIn('cp "$HERE/hooks/test_integrity.py" "$PLUGIN_DEST/hooks/test_integrity.py"', install_agy)
        self.assertIn('cp "$HERE/tools/"*.py "$PLUGIN_DEST/tools/"', install_agy)

        install_sh = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn('for f in "$HERE"/hooks/*.py; do', install_sh)
        self.assertIn('for f in "$HERE"/tools/*.py; do', install_sh)

    def test_test_integrity_modules_are_stdlib_only_and_entrypoints_are_executable(self):
        stdlib_names = sys.stdlib_module_names
        local_sibling_modules = {
            "test_integrity",
            "agy_hook_io",
            "agy_role_tracker",
        }
        modules = [
            ("hooks/test_integrity.py", False),
            ("hooks/test_integrity_guard.py", True),
            ("agy-plugin/hooks/agy_test_integrity_guard.py", True),
            ("tools/test_integrity.py", True),
        ]
        for rel, is_entrypoint in modules:
            path = ROOT / rel
            with self.subTest(module=rel):
                self.assertTrue(path.is_file(), f"Missing {rel}")
                source = path.read_text(encoding="utf-8")
                if is_entrypoint:
                    self.assertTrue(source.startswith("#!/usr/bin/env python3"), f"{rel} missing python3 shebang")
                    self.assertTrue(path.stat().st_mode & stat.S_IXUSR, f"{rel} must be executable")
                tree = ast.parse(source, filename=rel)
                imported: set[str] = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            imported.add(alias.name.split(".")[0])
                    elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                        imported.add(node.module.split(".")[0])
                non_stdlib = sorted(
                    name for name in imported
                    if name not in stdlib_names and name not in local_sibling_modules
                )
                self.assertEqual(non_stdlib, [], f"{rel} has non-stdlib imports: {non_stdlib}")

    def test_agent_guidance_and_readme_document_test_integrity_and_overrides(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for token in (
            "test_integrity_guard.py",
            "agy_test_integrity_guard.py",
            "tools/test_integrity.py",
            "grant-override",
            "revoke-override",
            "verification.py finalize",
        ):
            self.assertIn(token, readme, f"README.md missing '{token}'")

        agent_contracts = [
            ("agents/team-lead.md", ("STATUS: NEEDS YOU", "grant-override", "test_integrity.py check")),
            ("agents/feature-builder.md", ("test_integrity_guard", "grant-override", "STATUS: NEEDS YOU")),
            ("agents/test-writer.md", ("test_integrity_guard", "grant-override", "STATUS: NEEDS YOU")),
            ("agents/code-reviewer.md", ("test_integrity.py check", "grant-override")),
            ("agy-plugin/agents/team-lead.md", ("agy_test_integrity_guard", "grant-override", "test_integrity.py")),
            ("agy-plugin/agents/feature-builder.md", ("test_integrity_guard", "grant-override", "STATUS: NEEDS YOU")),
            ("agy-plugin/agents/test-writer.md", ("test_integrity_guard", "grant-override", "STATUS: NEEDS YOU")),
            ("agy-plugin/agents/code-reviewer.md", ("test_integrity.py", "check")),
        ]
        for rel, required_tokens in agent_contracts:
            text = (ROOT / rel).read_text(encoding="utf-8")
            for token in required_tokens:
                with self.subTest(doc=rel, token=token):
                    self.assertIn(token, text, f"{rel} missing '{token}'")


if __name__ == "__main__":
    unittest.main()
