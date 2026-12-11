from __future__ import annotations

import json
import os
import subprocess
import time
import unittest
import urllib.error
import urllib.request
import warnings

from tests.mocks import FakeBinDir, MockLangfuseServer, TempGitRepo


class MockLangfuseServerTests(unittest.TestCase):
    def test_records_post_and_get_requests(self) -> None:
        with MockLangfuseServer() as srv:
            self.assertTrue(srv.base_url.startswith("http://127.0.0.1:"))

            payload = {"batch": [{"id": "evt-1", "type": "trace-create"}]}
            req = urllib.request.Request(
                f"{srv.base_url}/api/public/ingestion",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Custom-Header": "dd-test",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 207)
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {})

            with urllib.request.urlopen(
                f"{srv.base_url}/api/public/health?ping=1", timeout=5
            ) as resp:
                self.assertEqual(resp.status, 207)
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {})

            recorded = srv.requests
            self.assertEqual(len(recorded), 2)

            post_rec = recorded[0]
            self.assertEqual(post_rec["method"], "POST")
            self.assertEqual(post_rec["path"], "/api/public/ingestion")
            self.assertEqual(post_rec["headers"].get("X-Custom-Header"), "dd-test")
            self.assertEqual(post_rec["json"], payload)
            self.assertEqual(json.loads(post_rec["body"]), payload)

            get_rec = recorded[1]
            self.assertEqual(get_rec["method"], "GET")
            self.assertEqual(get_rec["path"], "/api/public/health?ping=1")
            self.assertEqual(get_rec["body"], "")
            self.assertIsNone(get_rec["json"])

    def test_records_non_json_post_body(self) -> None:
        with MockLangfuseServer() as srv:
            req = urllib.request.Request(
                f"{srv.base_url}/raw",
                data=b"plain-text-payload",
                headers={"Content-Type": "text/plain"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 207)

            self.assertEqual(len(srv.requests), 1)
            self.assertEqual(srv.requests[0]["body"], "plain-text-payload")
            self.assertIsNone(srv.requests[0]["json"])

    def test_set_behavior_updates_status_and_delay(self) -> None:
        with MockLangfuseServer(status_code=200) as srv:
            srv.set_behavior(500, delay_s=0.05)
            req = urllib.request.Request(
                f"{srv.base_url}/api/public/ingestion",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            start = time.monotonic()
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            elapsed = time.monotonic() - start
            self.assertEqual(ctx.exception.code, 500)
            ctx.exception.close()
            self.assertGreaterEqual(elapsed, 0.04)

            srv.set_behavior(201, delay_s=0.0)
            with urllib.request.urlopen(f"{srv.base_url}/ok", timeout=5) as resp:
                self.assertEqual(resp.status, 201)

    def test_clean_teardown_closes_socket_without_resource_warning(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with MockLangfuseServer() as srv:
                url = f"{srv.base_url}/health"
                with urllib.request.urlopen(url, timeout=5) as resp:
                    self.assertEqual(resp.status, 207)
            # Idempotent stop
            srv.stop()

        resource_warnings = [
            w for w in caught if issubclass(w.category, ResourceWarning)
        ]
        self.assertEqual(resource_warnings, [])

        with self.assertRaises(urllib.error.URLError):
            urllib.request.urlopen(url, timeout=1)


class FakeBinDirTests(unittest.TestCase):
    def test_shim_invocation_and_call_recording(self) -> None:
        shims = {
            "gh": 'echo "gh-out:$1:$2"',
            "agy": (
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "print('agy-out:' + '|'.join(sys.argv[1:]))\n"
            ),
            "unused": "echo never",
        }
        with FakeBinDir(shims) as bins:
            env = bins.env()
            proc1 = subprocess.run(
                ["gh", "pr", "view", "--json", "state"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(proc1.stdout.strip(), "gh-out:pr:view")

            proc2 = subprocess.run(
                ["gh", "api", "repos/owner/name"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(proc2.stdout.strip(), "gh-out:api:repos/owner/name")

            proc3 = subprocess.run(
                ["agy", "plugin", "validate", "path with spaces"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                proc3.stdout.strip(), "agy-out:plugin|validate|path with spaces"
            )

            self.assertEqual(
                bins.calls("gh"),
                [
                    ["pr", "view", "--json", "state"],
                    ["api", "repos/owner/name"],
                ],
            )
            self.assertEqual(
                bins.calls("agy"),
                [["plugin", "validate", "path with spaces"]],
            )
            self.assertEqual(bins.calls("unused"), [])

    def test_path_isolation_and_exit_code_preservation(self) -> None:
        with FakeBinDir({"failbin": "exit 42"}) as bins:
            base = {"PATH": "/usr/bin:/bin", "CUSTOM": "1"}
            env = bins.env(base)
            self.assertEqual(base["PATH"], "/usr/bin:/bin")
            self.assertEqual(
                env["PATH"], f"{bins.path}{os.pathsep}/usr/bin:/bin"
            )
            self.assertEqual(env["CUSTOM"], "1")

            proc = subprocess.run(
                ["failbin", "--flag", "value with space"],
                env=bins.env(),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 42)
            self.assertEqual(
                bins.calls("failbin"), [["--flag", "value with space"]]
            )

    def test_cleanup_removes_temp_dir(self) -> None:
        with FakeBinDir({"tool": "echo hi"}) as bins:
            bin_dir = bins.path
            self.assertTrue(bin_dir.is_dir())
            self.assertTrue((bin_dir / "tool").is_file())
        self.assertFalse(bin_dir.exists())

    def test_rejects_invalid_shim_names(self) -> None:
        for bad_name in ("", "../escape", "sub/cmd", ".", ".."):
            with self.subTest(name=bad_name):
                with self.assertRaises(ValueError):
                    FakeBinDir({bad_name: "echo bad"})


class TempGitRepoTests(unittest.TestCase):
    def test_init_with_files_write_and_commit_all(self) -> None:
        with TempGitRepo(
            {"README.md": "# Demo\n", "nested/a.txt": "alpha\n"}
        ) as repo:
            self.assertTrue(repo.path.is_dir())
            self.assertEqual((repo.path / "README.md").read_text(), "# Demo\n")
            self.assertEqual(
                (repo.path / "nested" / "a.txt").read_text(), "alpha\n"
            )

            branch = repo.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            self.assertEqual(branch, "main")

            initial_head = repo.head()
            self.assertEqual(len(initial_head), 40)

            written = repo.write("nested/b.txt", "beta\n")
            self.assertEqual(written, repo.path / "nested" / "b.txt")
            self.assertEqual(written.read_text(), "beta\n")

            new_head = repo.commit_all("Add beta")
            self.assertEqual(len(new_head), 40)
            self.assertNotEqual(new_head, initial_head)
            self.assertEqual(new_head, repo.head())

            status = repo.git("status", "--porcelain").stdout.strip()
            self.assertEqual(status, "")

    def test_custom_branch_and_no_initial_files(self) -> None:
        with TempGitRepo(branch="develop") as repo:
            branch = repo.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            self.assertEqual(branch, "develop")
            self.assertEqual(len(repo.head()), 40)
            self.assertEqual(repo.git("status", "--porcelain").stdout.strip(), "")

    def test_add_worktree_and_cleanup(self) -> None:
        with TempGitRepo({"app.py": "VALUE = 1\n"}) as repo:
            repo_path = repo.path
            wt_detached = repo.add_worktree("detached-wt")
            wt_branch = repo.add_worktree("feature-wt", branch="feat/demo")

            self.assertTrue(wt_detached.is_dir())
            self.assertTrue(wt_branch.is_dir())
            self.assertEqual((wt_detached / "app.py").read_text(), "VALUE = 1\n")
            self.assertEqual((wt_branch / "app.py").read_text(), "VALUE = 1\n")

            wt_branch_name = repo.git(
                "rev-parse", "--abbrev-ref", "HEAD", cwd=wt_branch
            ).stdout.strip()
            self.assertEqual(wt_branch_name, "feat/demo")

            worktrees = repo.git("worktree", "list", "--porcelain").stdout
            self.assertIn(str(wt_detached), worktrees)
            self.assertIn(str(wt_branch), worktrees)

        self.assertFalse(repo_path.exists())
        self.assertFalse(wt_detached.exists())
        self.assertFalse(wt_branch.exists())

    def test_write_rejects_path_traversal(self) -> None:
        with TempGitRepo() as repo:
            with self.assertRaises(ValueError):
                repo.write("../escape.txt", "nope")


if __name__ == "__main__":
    unittest.main()
