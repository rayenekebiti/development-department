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

    def test_container_egress_is_allowlisted(self):
        squid = (ROOT / "sandbox" / "squid.conf").read_text()
        domains = (ROOT / "sandbox" / "allowed-domains.txt").read_text().splitlines()
        self.assertIn("http_access allow allowed_sites", squid)
        self.assertIn("http_access deny all", squid)
        self.assertIn(".anthropic.com", domains)


if __name__ == "__main__":
    unittest.main()
