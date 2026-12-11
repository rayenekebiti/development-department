import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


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


if __name__ == "__main__":
    unittest.main()
