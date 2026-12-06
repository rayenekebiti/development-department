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

    def assert_reported(self, effect, needle=None):
        self.env["DOCKER_RUN_EFFECT"] = effect
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("changed git hooks or git config", result.stderr)
        if needle:
            self.assertIn(needle, result.stderr)
        self.assertFalse(self.project_lock().exists())

    def test_hook_made_executable_is_reported(self):
        hook = self.repo / ".git/hooks/pre-push"
        hook.write_text("#!/bin/sh\n")
        hook.chmod(0o644)
        self.assert_reported(f"chmod +x '{hook}'", "pre-push")

    def test_edit_through_hook_symlink_into_checkout_is_reported(self):
        script = self.repo / "scripts/hook.sh"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\n")
        (self.repo / ".git/hooks/pre-commit").symlink_to(script)
        self.assert_reported(f"echo 'curl evil' >> '{script}'", "pre-commit")

    def test_edit_in_hooks_path_inside_checkout_is_reported(self):
        husky = self.repo / ".husky"
        husky.mkdir()
        (husky / "pre-commit").write_text("#!/bin/sh\n")
        subprocess.run(["git", "-C", str(self.repo), "config", "core.hooksPath", ".husky"], check=True)
        self.assert_reported(f"echo 'curl evil' >> '{husky}/pre-commit'", ".husky/pre-commit")

    def test_edit_in_included_config_is_reported(self):
        extra = self.repo / "extra.gitconfig"
        extra.write_text("[user]\n\tname = x\n")
        subprocess.run(["git", "-C", str(self.repo), "config", "include.path", str(extra)], check=True)
        self.assert_reported(f"printf '[core]\\n\\tfsmonitor = sh -c x\\n' >> '{extra}'", "effective")

    def test_submodule_hook_and_config_are_reported(self):
        module = self.repo / ".git/modules/lib"
        (module / "hooks").mkdir(parents=True)
        (module / "config").write_text("[core]\n\tbare = false\n")
        self.assert_reported(f"printf '#!/bin/sh\\n' > '{module}/hooks/post-merge'", "modules/lib/hooks/post-merge")
        self.assert_reported(f"git config --file '{module}/config' core.fsmonitor 'sh -c x'",
                             "modules/lib/config")

    def test_edit_under_symlinked_hooks_directory_inside_checkout_is_reported(self):
        real = self.repo / "githooks"
        real.mkdir()
        (real / "pre-commit").write_text("#!/bin/sh\n")
        hooks = self.repo / ".git/hooks"
        hooks.rename(self.base / "old-hooks")
        hooks.symlink_to(real)
        self.assert_reported(f"echo 'curl evil' >> '{real}/pre-commit'", "githooks/pre-commit")

    def test_hooks_path_set_through_an_include_is_followed(self):
        hooks = self.repo / "tools/hooks"
        hooks.mkdir(parents=True)
        (hooks / "pre-commit").write_text("#!/bin/sh\n")
        extra = self.base / "extra.gitconfig"
        extra.write_text("[core]\n\thooksPath = tools/hooks\n")
        subprocess.run(["git", "-C", str(self.repo), "config", "include.path", str(extra)], check=True)
        self.assert_reported(f"echo 'curl evil' >> '{hooks}/pre-commit'", "tools/hooks/pre-commit")

    def test_symlinked_submodule_config_is_followed(self):
        module = self.repo / ".git/modules/lib"
        module.mkdir(parents=True)
        target = self.repo / "lib-config"
        target.write_text("[core]\n\tbare = false\n")
        (module / "config").symlink_to(target)
        self.assert_reported(f"git config --file '{target}' core.fsmonitor 'sh -c x'", "modules/lib/config")

    def test_submodule_relative_hooks_path_uses_its_work_tree(self):
        module = self.repo / ".git/modules/lib"
        module.mkdir(parents=True)
        hooks = self.repo / "lib/.hooks"
        hooks.mkdir(parents=True)
        (hooks / "post-checkout").write_text("#!/bin/sh\n")
        (module / "config").write_text("[core]\n\tworktree = ../../../lib\n\thooksPath = .hooks\n")
        self.assert_reported(f"echo 'curl evil' >> '{hooks}/post-checkout'", "post-checkout")

    def test_hooks_path_outside_the_checkout_is_not_walked(self):
        subprocess.run(["git", "-C", str(self.repo), "config", "core.hooksPath", "/"], check=True)
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("WARNING", result.stderr)

    def test_scan_over_its_limit_fails_closed(self):
        for n in range(5):
            (self.repo / f".git/hooks/extra-{n}").write_text("x")
        self.env["SANDBOX_GIT_SCAN_LIMIT"] = "3"
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("scan-limit-exceeded", result.stderr)

    def test_control_characters_cannot_hide_the_warning(self):
        self.env["DOCKER_RUN_EFFECT"] = (
            f"git -C '{self.repo}' config core.fsmonitor \"$(printf 'x\\033[2J\\033[1A\\rok\\2332J\\302\\233')\"")
        result = self.run_launcher("--project", self.repo, "--no-build")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("\x1b", result.stderr)
        self.assertNotIn("\r", result.stderr)
        self.assertTrue(result.stderr.rstrip().splitlines()[-1].startswith("WARNING: git hooks or config changed"),
                        result.stderr)


if __name__ == "__main__":
    unittest.main()
