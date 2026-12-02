import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("astryx_route", ROOT / "tools" / "astryx_route.py")
astryx_route = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(astryx_route)


class ReactRanges(unittest.TestCase):
    def test_react_19_ranges(self):
        for spec in (
            "19.0.0", "^19.1", "~20.0.0", ">=18 <20", ">=18 <19.1", "<19.0.1", "<=19",
            ">18", ">18.0.0", ">19.0.0 <19.0.2", ">19.0.0 <=19", ">19.0.0-beta <19.0.1",
            "^18 || ^19", "^18 || *", "18 - 20", "18.x - 19.x", "18 - 19.x", "18 - *", "* - 19",
            "workspace:^19", "*", "*.*",
        ):
            with self.subTest(spec=spec):
                self.assertTrue(astryx_route.react_supports_19(spec))

    def test_older_or_unknown_ranges_do_not_authorize_adoption(self):
        for spec in (
            None, "", "18.2.0", "^18.2", ">=16 <19", ">=16 <19.0.0", "16 - 18",
            "^18.2.0 <19.1", "~18.2.0 <19.1", ">=20 <20", ">19.0.0 <19.0.1",
            ">19 <20", "npm:react@>19 <20", "19.0.0-beta", "npm:react@19.0.0-beta",
            "18.2.0-19", "18.2.0+19", "npm:react@18.2.0-19", "workspace:*", "catalog:react",
        ):
            with self.subTest(spec=spec):
                self.assertFalse(astryx_route.react_supports_19(spec))

    def test_missing_node_conservatively_blocks_new_adoption(self):
        with mock.patch.object(astryx_route.shutil, "which", return_value=None):
            for spec in ("^19.0.0", "*", "x", "latest", "next", "canary", "npm:react@latest"):
                with self.subTest(spec=spec):
                    astryx_route.react_supports_19.cache_clear()
                    self.assertFalse(astryx_route.react_supports_19(spec))
        astryx_route.react_supports_19.cache_clear()


class Routing(unittest.TestCase):
    def project(self, manifest=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        if manifest is not None:
            (root / "package.json").write_text(json.dumps(manifest))
        return root

    def test_existing_astryx_project_uses_astryx_without_a_new_request(self):
        root = self.project({"dependencies": {"react": "^19.0.0", astryx_route.CORE: "0.7.2"}})
        result = astryx_route.route_project(root)
        self.assertEqual(result["route"], "existing")
        self.assertTrue(result["use_astryx"])

    def test_explicit_request_on_react_19_authorizes_adoption(self):
        root = self.project({"dependencies": {"react": "^19.0.0", "react-dom": "^19.0.0"}})
        result = astryx_route.route_project(root, requested=True)
        self.assertEqual(result["route"], "requested")
        self.assertTrue(result["use_astryx"])

    def test_react_18_blocks_explicit_adoption(self):
        root = self.project({"dependencies": {"react": "^18.2.0"}})
        result = astryx_route.route_project(root, requested=True)
        self.assertEqual(result["route"], "blocked")
        self.assertFalse(result["use_astryx"])

    def test_mismatched_react_dom_blocks_explicit_adoption(self):
        root = self.project({"dependencies": {"react": "^19.0.0", "react-dom": "^18.2.0"}})
        result = astryx_route.route_project(root, requested=True)
        self.assertEqual(result["route"], "blocked")
        self.assertFalse(result["use_astryx"])
        self.assertTrue(result["react_19_supported"])
        self.assertFalse(result["react_dom_19_supported"])

    def test_missing_react_dom_blocks_explicit_adoption(self):
        root = self.project({"dependencies": {"react": "^19.0.0"}})
        result = astryx_route.route_project(root, requested=True)
        self.assertEqual(result["route"], "blocked")
        self.assertFalse(result["use_astryx"])

    def test_existing_react_stack_is_preserved_by_default(self):
        root = self.project({"dependencies": {"react": "^19.0.0", "@mui/material": "^7.0.0"}})
        result = astryx_route.route_project(root)
        self.assertEqual(result["route"], "preserve")
        self.assertFalse(result["use_astryx"])

    def test_non_react_stack_is_preserved(self):
        root = self.project({"dependencies": {"vue": "^3.5.0"}})
        result = astryx_route.route_project(root, requested=True)
        self.assertEqual(result["route"], "blocked")
        self.assertFalse(result["use_astryx"])

    def test_greenfield_without_manifest_does_not_assume_react(self):
        root = self.project()
        self.assertEqual(astryx_route.route_project(root)["route"], "preserve")
        self.assertEqual(astryx_route.route_project(root, requested=True)["route"], "blocked")

    def test_invalid_manifest_never_authorizes_adoption(self):
        root = self.project()
        (root / "package.json").write_text("not json")
        self.assertEqual(astryx_route.route_project(root)["route"], "preserve")
        self.assertEqual(astryx_route.route_project(root, requested=True)["route"], "blocked")

    def test_cli_emits_json(self):
        root = self.project({"dependencies": {"vue": "^3.5.0"}})
        run = subprocess.run(
            ["python3", str(ROOT / "tools" / "astryx_route.py"), str(root)],
            check=True, capture_output=True, text=True,
        )
        self.assertEqual(json.loads(run.stdout)["route"], "preserve")


class AgentContract(unittest.TestCase):
    def test_agent_keeps_verification_and_conditional_astryx_rules(self):
        text = (ROOT / "agents" / "frontend-ux.md").read_text()
        frontmatter = text.split("---", 2)[1]
        self.assertNotIn("astryx:astryx", frontmatter)
        for required in ("--requested", "preserve", "existing", "375px", "768px", "1440px", "WCAG 2.2 AA"):
            with self.subTest(required=required):
                self.assertIn(required, text)


class Installer(unittest.TestCase):
    def install(self, *args):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "home"
        fake_bin = Path(tmp.name) / "bin"
        fake_bin.mkdir(parents=True)
        (home / ".claude" / "skills" / "webapp-testing").mkdir(parents=True)
        log = Path(tmp.name) / "claude.log"
        claude = fake_bin / "claude"
        claude.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$CLAUDE_LOG"\n')
        claude.chmod(0o755)
        env = os.environ.copy()
        env.update({"HOME": str(home), "PATH": f"{fake_bin}:/usr/bin:/bin", "CLAUDE_LOG": str(log)})
        run = subprocess.run(
            [str(ROOT / "install.sh"), *args], env=env, capture_output=True, text=True, timeout=30,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        return run, calls, home

    def test_default_install_does_not_add_astryx(self):
        run, calls, home = self.install()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(any("astryx" in call for call in calls))
        self.assertTrue((home / ".claude" / "tools" / "development-department" / "astryx_route.py").is_file())

    def test_opt_in_adds_astryx_marketplace_and_plugin(self):
        run, calls, _ = self.install("--astryx")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("plugin marketplace add meta/astryx", calls)
        self.assertIn("plugin install astryx@astryx", calls)

    def test_no_plugins_does_not_call_claude(self):
        run, calls, _ = self.install("--no-plugins")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(calls, [])

    def test_no_plugins_and_astryx_are_rejected_together(self):
        run, _, _ = self.install("--no-plugins", "--astryx")
        self.assertEqual(run.returncode, 2)
        self.assertIn("cannot be combined", run.stderr)


if __name__ == "__main__":
    unittest.main()
