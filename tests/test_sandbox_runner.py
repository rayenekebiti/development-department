import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "sandbox" / "run.sh"


class SandboxRunnerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.repo = self.base / "checkout"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.log = self.base / "docker.log"
        docker = self.bin / "docker"
        docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$DOCKER_LOG"\n'
                          'case "$*" in *"run --rm agent"*) eval "${DOCKER_RUN_EFFECT:-:}" ;; esac\nexit 0\n')
        docker.chmod(0o755)
        self.env = os.environ.copy()
        self.env.update({
            "PATH": str(self.bin) + os.pathsep + self.env["PATH"],
            "DOCKER_LOG": str(self.log),
            "HOME": str(self.base / "home"),
            "XDG_CACHE_HOME": str(self.base / "cache"),
        })
        (self.base / "home").mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def run_launcher(self, *args):
        return subprocess.run([str(RUNNER), *map(str, args)], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def project_lock(self):
        slug = re.sub("[^A-Za-z0-9_.-]", "", self.repo.name).lower()
        checksum = subprocess.check_output(["cksum"], input=str(self.repo), text=True).split()[0]
        name = f"development-department-{slug}-{checksum}-{os.getuid()}-{os.getgid()}.lock"
        return self.base / "cache/development-department/locks" / name

    def test_success_stops_containers_and_removes_login_volume_only_on_cleanup(self):
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log.read_text()
        self.assertIn("run --rm agent --agent team-lead", log)
        self.assertIn("down --remove-orphans", log)
        self.assertNotIn("down --volumes", log)
        self.assertFalse(self.project_lock().exists())

        result = self.run_launcher("--project", self.repo, "--no-build", "--cleanup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("down --volumes --remove-orphans", self.log.read_text())

    def test_concurrent_launch_is_refused_without_tearing_down_active_session(self):
        lock = self.project_lock()
        lock.mkdir(parents=True)
        result = self.run_launcher("--project", self.repo, "--no-build", "--cleanup")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Another launcher", result.stderr)
        log = self.log.read_text() if self.log.exists() else ""
        self.assertNotIn("run --rm agent", log)
        self.assertNotIn("down --", log)

    def test_repository_subdirectory_is_rejected(self):
        child = self.repo / "src"
        child.mkdir()
        result = self.run_launcher("--project", child, "--no-build")
        self.assertEqual(result.returncode, 2)
        self.assertIn("repository root", result.stderr)
        self.assertNotIn("run --rm agent", self.log.read_text())

    def test_clean_session_prints_no_git_warning(self):
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("WARNING", result.stderr)
        self.assertFalse(self.project_lock().exists())

    def test_planted_git_hook_and_config_are_reported(self):
        self.env["DOCKER_RUN_EFFECT"] = (
            f"printf '#!/bin/sh\\n' > '{self.repo}/.git/hooks/post-checkout'; "
            f"git -C '{self.repo}' config core.fsmonitor 'sh -c planted'")
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("changed git hooks or git config", result.stderr)
        self.assertIn("post-checkout", result.stderr)
        self.assertIn("fsmonitor", result.stderr)
        self.assertIn("down --remove-orphans", self.log.read_text())
        self.assertFalse(self.project_lock().exists())

    def test_symlinked_hooks_directory_is_reported(self):
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        self.env["DOCKER_RUN_EFFECT"] = (
            f"mv '{self.repo}/.git/hooks' '{self.base}/old-hooks'; "
            f"ln -s '{elsewhere}' '{self.repo}/.git/hooks'")
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(f"-> {elsewhere}", result.stderr)

    def test_symlinked_hook_file_is_reported(self):
        target = self.base / "payload"
        target.write_text("#!/bin/sh\n")
        self.env["DOCKER_RUN_EFFECT"] = f"ln -s '{target}' '{self.repo}/.git/hooks/pre-commit'"
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(f"pre-commit -> {target}", result.stderr)

    def test_control_characters_cannot_hide_the_warning(self):
        self.env["DOCKER_RUN_EFFECT"] = (
            f"git -C '{self.repo}' config core.fsmonitor \"$(printf 'x\\033[2J\\033[1A\\rok')\"")
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("\x1b", result.stderr)
        self.assertNotIn("\r", result.stderr)
        self.assertTrue(result.stderr.rstrip().splitlines()[-1].startswith("WARNING: git hooks or config changed"),
                        result.stderr)


if __name__ == "__main__":
    unittest.main()
