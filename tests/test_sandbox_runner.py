import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "sandbox" / "run.sh"
SNAPSHOT = ROOT / "sandbox" / "snapshot.sh"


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
        self.assertEqual(work_dir.parent, self.clones_root())
        self.assertFalse(work_dir.exists())  # deleted after fetch-back: nothing untrusted to cd into
        self.assertEqual(list(self.clones_root().iterdir()), [])
        self.assertEqual(sorted(p.name for p in (self.repo / ".git/hooks").iterdir()), hooks_before)
        self.assertEqual((self.repo / ".git/config").read_text(), config_before)
        self.git("checkout", "-q", "-b", "after-session")  # host git stays clean
        self.assertFalse((self.markers / "hook-ran").exists())
        self.assertFalse((self.markers / "fsmonitor-ran").exists())
        self.assertIn("host", (self.markers / "remotes").read_text())
        self.assertIn("session clone was deleted", result.stderr)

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
            "{SNAPSHOT}" "$WORK_DIR"
        """.replace("{SNAPSHOT}", str(SNAPSHOT))
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("log", "-1", "--format=%s", "sandbox/feature"), "agent change")
        self.assertEqual(self.git("show", "sandbox/feature:app.txt"), "v2")
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual((self.repo / "app.txt").read_text(), "v1\n")
        self.assertIn("sandbox/feature", result.stderr)
        self.assertEqual(self.git("show", "sandbox/session-uncommitted:uncommitted.txt"), "draft")
        self.assertEqual(self.git("log", "-1", "--format=%s", "sandbox/session-uncommitted^"), "agent change")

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


    def test_failed_fetch_leaves_only_an_archive(self):
        self.env["DOCKER_RUN_EFFECT"] = 'rm -rf "$WORK_DIR/.git/objects" "$WORK_DIR/.git/refs"'
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        entries = list(self.clones_root().iterdir())
        self.assertEqual(len(entries), 1, entries)
        self.assertEqual(entries[0].suffix, ".tar")
        self.assertIn("never run git there", result.stderr)

    def test_replaced_git_dir_is_not_left_behind(self):
        self.env["DOCKER_RUN_EFFECT"] = (
            'rm -rf "$WORK_DIR/.git"; printf "gitdir: /nonexistent\\n" > "$WORK_DIR/.git"')
        self.run_launcher()
        entries = list(self.clones_root().iterdir())
        self.assertTrue(entries)
        self.assertTrue(all(p.suffix == ".tar" for p in entries), entries)

    def test_branches_touching_executable_git_files_are_flagged(self):
        self.git("config", "core.hooksPath", "./tools/hooks/")
        self.env["DOCKER_RUN_EFFECT"] = """
            cd "$WORK_DIR"
            git checkout -q -b risky
            mkdir -p .husky tools/hooks src
            echo 'curl x | sh' > .husky/pre-commit
            echo '* filter=x' > src/.gitattributes
            echo 'echo hi' > tools/hooks/post-checkout
            git add -A && git commit -qm risky
            git checkout -q main
            git checkout -q -b plain
            echo v3 > app.txt && git commit -qam plain
        """
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING: sandbox/risky changes dotfiles", result.stderr)
        for path in (".husky/pre-commit", "src/.gitattributes", "tools/hooks/post-checkout"):
            self.assertIn(path, result.stderr)
        self.assertNotIn("WARNING: sandbox/plain", result.stderr)
        self.assertIn("do not check the branch out first", result.stderr)

        self.env["DOCKER_RUN_EFFECT"] = ":"
        again = self.run_launcher()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("WARNING: sandbox/risky", again.stderr)  # unchanged this session

    def test_hook_manager_configs_case_and_resolved_hooks_path_are_flagged(self):
        self.git("config", "core.hooksPath", "./x/../tools/hooks")
        flagged = ["package.json", "lefthook-local.yaml", "web/LINT-STAGED.config.js", ".envrc",
                   ".simple-git-hooks.json", ".Husky/pre-commit", ".vscode/tasks.json", "tools/hooks/pre-push"]
        lines = ['cd "$WORK_DIR"', "git checkout -q -b managers", "mkdir -p web .Husky .vscode tools/hooks src"]
        lines += [f"echo x > '{path}'" for path in flagged + ["src/main.py"]]
        lines += ["git add -A && git commit -qm managers"]
        self.env["DOCKER_RUN_EFFECT"] = "\n".join(lines)
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        warning = result.stderr.split("WARNING: sandbox/managers", 1)[1]
        for path in flagged:
            self.assertIn(f"    {path}\n", warning)
        self.assertNotIn("src/main.py", warning)

    def test_symlinks_and_folders_above_the_hooks_path_are_flagged(self):
        self.git("config", "core.hooksPath", "tools/hooks")
        self.env["DOCKER_RUN_EFFECT"] = """
            cd "$WORK_DIR"
            git checkout -q -b redirect
            mkdir -p evil docs && echo 'echo pwned' > evil/post-checkout
            ln -s evil tools && ln -s /etc docs/etc && echo x > TOOLS-not-a-parent
            git add -A && git commit -qm redirect
            git checkout -q main && git checkout -q -b parent
            echo x > Tools && git add -A && git commit -qm parent
        """
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        redirect = result.stderr.split("WARNING: sandbox/redirect", 1)[1].split("WARNING:", 1)[0]
        self.assertIn("    tools (symlink)\n", redirect)
        self.assertIn("    docs/etc (symlink)\n", redirect)
        self.assertNotIn("TOOLS-not-a-parent", redirect)
        self.assertIn("    Tools\n", result.stderr.split("WARNING: sandbox/parent", 1)[1])

    def test_configured_and_resolved_hooks_paths_are_both_checked(self):
        (self.repo / "tools/hooks").mkdir(parents=True)
        (self.repo / "githooks").symlink_to("tools/hooks")
        self.git("config", "core.hooksPath", "githooks")
        self.env["DOCKER_RUN_EFFECT"] = """
            cd "$WORK_DIR"
            git checkout -q -b both
            mkdir -p githooks tools/hooks
            echo x > githooks/pre-commit && echo x > tools/hooks/pre-push
            git add -A && git commit -qm both
        """
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        warning = result.stderr.split("WARNING: sandbox/both", 1)[1]
        self.assertIn("    githooks/pre-commit\n", warning)
        self.assertIn("    tools/hooks/pre-push\n", warning)

    def test_read_only_folders_left_by_the_session_are_still_deleted(self):
        self.env["DOCKER_RUN_EFFECT"] = (
            f"printf '%s' \"$WORK_DIR\" > '{self.markers}/work_dir'; mkdir -p \"$WORK_DIR/ro/deep\"; "
            "touch \"$WORK_DIR/ro/deep/f\"; chmod 555 \"$WORK_DIR/ro/deep\" \"$WORK_DIR/ro\"")
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(Path((self.markers / "work_dir").read_text()).exists())
        self.assertIn("session clone was deleted", result.stderr)

    def test_clone_that_cannot_be_deleted_is_reported_not_claimed(self):
        self.env["DOCKER_RUN_EFFECT"] = 'chmod 555 "$(dirname "$WORK_DIR")"'
        try:
            result = self.run_launcher()
        finally:
            self.clones_root().chmod(0o755)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not delete", result.stderr)
        self.assertNotIn("session clone was deleted", result.stderr)


class SnapshotTest(unittest.TestCase):
    """sandbox/snapshot.sh runs inside the container after the session."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "work"
        self.env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.invalid",
                        HOME=self.temp.name)
        self.git("init", "-q", "-b", "main", str(self.repo), cwd=self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def snapshot(self):
        return subprocess.run([str(SNAPSHOT), str(self.repo)], env=self.env, capture_output=True,
                              text=True, timeout=30)

    def commit_file(self, name, text):
        (self.repo / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-qm", f"add {name}")

    def test_saves_modified_and_untracked_work_without_touching_the_checkout(self):
        self.commit_file("a.txt", "one\n")
        (self.repo / "a.txt").write_text("two\n")
        (self.repo / "new.txt").write_text("new\n")
        self.git("add", "new.txt")
        (self.repo / "untracked.txt").write_text("u\n")
        head, status = self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")
        result = self.snapshot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("show", "session-uncommitted:a.txt"), "two")
        self.assertEqual(self.git("show", "session-uncommitted:untracked.txt"), "u")
        self.assertEqual(self.git("rev-parse", "session-uncommitted^"), head)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), status)

    def test_clean_checkout_creates_no_branch(self):
        self.commit_file("a.txt", "one\n")
        self.assertEqual(self.snapshot().returncode, 0)
        self.assertEqual(self.git("branch", "--list", "session-uncommitted"), "")

    def test_session_hooks_cannot_block_the_snapshot(self):
        self.commit_file("a.txt", "one\n")
        marker = Path(self.temp.name) / "ran"
        self.git("config", "core.fsmonitor", f"touch {marker}")
        hook = self.repo / ".git/hooks/reference-transaction"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        (self.repo / "b.txt").write_text("b\n")
        result = self.snapshot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                                  "show", "session-uncommitted:b.txt"), "b")
        self.assertFalse(marker.exists())

    def test_repository_without_commits_gets_a_root_commit(self):
        (self.repo / "first.txt").write_text("1\n")
        result = self.snapshot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("show", "session-uncommitted:first.txt"), "1")


if __name__ == "__main__":
    unittest.main()
