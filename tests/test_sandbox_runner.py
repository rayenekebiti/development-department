import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "sandbox" / "run.sh"


class SandboxRunnerTest(unittest.TestCase):
    """The fake `docker` runs DOCKER_RUN_EFFECT where the container would run, with $WORK_DIR set."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.repo = self.base / "checkout"
        self.repo.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.log = self.base / "docker.log"
        self.markers = self.base / "markers"
        self.markers.mkdir()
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
            "GIT_AUTHOR_NAME": "Tests", "GIT_AUTHOR_EMAIL": "tests@example.invalid",
            "GIT_COMMITTER_NAME": "Tests", "GIT_COMMITTER_EMAIL": "tests@example.invalid",
        })
        (self.base / "home").mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "app.txt").write_text("v1\n")
        self.git("add", "app.txt")
        self.git("commit", "-qm", "initial")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def run_launcher(self, *args, project=None):
        return subprocess.run([str(RUNNER), "--project", str(project or self.repo), "--no-build", *map(str, args)],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def name(self, project=None):
        project = project or self.repo
        slug = re.sub("[^A-Za-z0-9_.-]", "", project.name).lower()
        checksum = subprocess.check_output(["cksum"], input=str(project), text=True).split()[0]
        return f"development-department-{slug}-{checksum}-{os.getuid()}-{os.getgid()}"

    def project_lock(self):
        return self.base / "cache/development-department/locks" / (self.name() + ".lock")

    def clones_root(self):
        return self.base / "cache/development-department/clones" / self.name()

    def work_dir(self):
        (clone,) = self.clones_root().iterdir()
        return clone

    def test_success_stops_containers_and_removes_login_volume_only_on_cleanup(self):
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log.read_text()
        self.assertIn("run --rm agent --agent team-lead", log)
        self.assertIn("down --remove-orphans", log)
        self.assertNotIn("down --volumes", log)
        self.assertFalse(self.project_lock().exists())

        result = self.run_launcher("--cleanup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("down --volumes --remove-orphans", self.log.read_text())
        self.assertFalse(self.clones_root().exists())

    def test_concurrent_launch_is_refused_without_tearing_down_active_session(self):
        lock = self.project_lock()
        lock.mkdir(parents=True)
        result = self.run_launcher("--cleanup")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Another launcher", result.stderr)
        log = self.log.read_text() if self.log.exists() else ""
        self.assertNotIn("run --rm agent", log)
        self.assertNotIn("down --", log)
        self.assertFalse(self.clones_root().exists())

    def test_repository_subdirectory_is_rejected(self):
        child = self.repo / "src"
        child.mkdir()
        result = self.run_launcher(project=child)
        self.assertEqual(result.returncode, 2)
        self.assertIn("repository root", result.stderr)
        self.assertNotIn("run --rm agent", self.log.read_text())

    def test_session_gets_a_fresh_clone_not_the_checkout(self):
        self.env["DOCKER_RUN_EFFECT"] = f"""
            printf '%s' "$WORK_DIR" > '{self.markers}/work_dir'
            git -C "$WORK_DIR" remote -v > '{self.markers}/remotes'
            printf '#!/bin/sh\\ntouch {self.markers}/hook-ran\\n' > "$WORK_DIR/.git/hooks/post-checkout"
            chmod +x "$WORK_DIR/.git/hooks/post-checkout"
            git -C "$WORK_DIR" config core.fsmonitor 'touch {self.markers}/fsmonitor-ran'
        """
        hooks_before = sorted(p.name for p in (self.repo / ".git/hooks").iterdir())
        config_before = (self.repo / ".git/config").read_text()
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        work_dir = Path((self.markers / "work_dir").read_text())
        self.assertEqual(work_dir, self.work_dir())
        self.assertNotEqual(work_dir.resolve(), self.repo.resolve())
        self.assertEqual(sorted(p.name for p in (self.repo / ".git/hooks").iterdir()), hooks_before)
        self.assertEqual((self.repo / ".git/config").read_text(), config_before)
        self.git("checkout", "-q", "-b", "after-session")  # host git stays clean
        self.assertFalse((self.markers / "hook-ran").exists())
        self.assertFalse((self.markers / "fsmonitor-ran").exists())
        self.assertIn("host", (self.markers / "remotes").read_text())
        self.assertIn("do not run git inside it", result.stderr)

    def test_upstream_origin_is_kept_for_the_session(self):
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        self.env["DOCKER_RUN_EFFECT"] = f"git -C \"$WORK_DIR\" remote get-url origin > '{self.markers}/origin'"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.markers / "origin").read_text().strip(), "https://github.com/example/project.git")

    def test_committed_work_comes_back_as_sandbox_branches(self):
        self.env["DOCKER_RUN_EFFECT"] = """
            git -C "$WORK_DIR" checkout -q -b feature
            echo v2 > "$WORK_DIR/app.txt"
            git -C "$WORK_DIR" commit -qam "agent change"
            echo draft > "$WORK_DIR/uncommitted.txt"
        """
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("log", "-1", "--format=%s", "sandbox/feature"), "agent change")
        self.assertEqual(self.git("show", "sandbox/feature:app.txt"), "v2")
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual((self.repo / "app.txt").read_text(), "v1\n")
        self.assertIn("sandbox/feature", result.stderr)
        self.assertTrue((self.work_dir() / "uncommitted.txt").exists())

    def test_hostile_clone_config_and_hooks_do_not_run_during_fetch_back(self):
        marker = self.markers
        settings = ["core.fsmonitor", "uploadpack.packObjectsHook", "core.sshCommand", "core.pager",
                    "diff.external", "filter.x.clean", "filter.x.smudge"]
        hooks = ["reference-transaction", "post-checkout", "pre-push", "post-update", "update",
                 "pre-receive", "post-receive", "push-to-checkout", "fsmonitor-watchman"]
        lines = [f"git -C \"$WORK_DIR\" config {key} 'touch {marker}/{key}'" for key in settings]
        lines += ["mkdir -p \"$WORK_DIR/hooks\"",
                  "git -C \"$WORK_DIR\" config core.hooksPath \"$WORK_DIR/hooks\""]
        for hook in hooks:
            for folder in ('"$WORK_DIR/hooks"', '"$WORK_DIR/.git/hooks"'):
                lines.append(f"printf '#!/bin/sh\\ntouch {marker}/hook-{hook}\\n' > {folder}/{hook}; "
                             f"chmod +x {folder}/{hook}")
        lines += ["echo '* filter=x' > \"$WORK_DIR/.gitattributes\"",
                  "git -C \"$WORK_DIR\" checkout -q -b planted",
                  "git -C \"$WORK_DIR\" -c core.hooksPath=/dev/null add .gitattributes",
                  "git -C \"$WORK_DIR\" -c core.hooksPath=/dev/null -c core.fsmonitor=false "
                  "commit -qm planted"]
        # The planting itself ran hooks/filters inside the "container"; only fetch-back counts.
        self.env["DOCKER_RUN_EFFECT"] = "\n".join(lines) + f"\nrm -f {marker}/*"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("log", "-1", "--format=%s", "sandbox/planted"), "planted")
        self.assertEqual(sorted(p.name for p in marker.iterdir()), [])

    def test_untrusted_branch_text_is_printed_safely(self):
        self.env["DOCKER_RUN_EFFECT"] = """
            git -C "$WORK_DIR" checkout -q -b odd
            git -C "$WORK_DIR" commit -q --allow-empty -m "$(printf 'x\\033[2J\\rhidden\\233')"
        """
        result = subprocess.run([str(RUNNER), "--project", str(self.repo), "--no-build"], env=self.env,
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"sandbox/odd", result.stderr)
        for byte in (b"\x1b", b"\r", b"\x9b"):
            self.assertNotIn(byte, result.stderr)

    def test_uncommitted_host_changes_are_flagged_not_copied(self):
        (self.repo / "app.txt").write_text("local edit\n")
        self.env["DOCKER_RUN_EFFECT"] = f"cp \"$WORK_DIR/app.txt\" '{self.markers}/seen'"
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not copied", result.stderr)
        self.assertEqual((self.markers / "seen").read_text(), "v1\n")

    def test_linked_worktree_session_starts_from_its_branch(self):
        worktree = self.base / "wt"
        self.git("worktree", "add", "-q", "-b", "topic", str(worktree))
        self.env["DOCKER_RUN_EFFECT"] = (
            f"git -C \"$WORK_DIR\" rev-parse --abbrev-ref HEAD > '{self.markers}/branch'")
        result = self.run_launcher(project=worktree)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.markers / "branch").read_text().strip(), "topic")

    def test_failed_session_still_fetches_committed_work(self):
        self.env["DOCKER_RUN_EFFECT"] = """
            git -C "$WORK_DIR" checkout -q -b partial
            git -C "$WORK_DIR" commit -q --allow-empty -m "partial work"
            exit 7
        """
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git("log", "-1", "--format=%s", "sandbox/partial"), "partial work")


if __name__ == "__main__":
    unittest.main()
