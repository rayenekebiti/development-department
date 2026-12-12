import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks"))
import evidence_gate  # noqa: E402
import team_loop  # noqa: E402
import test_integrity  # noqa: E402
import verification  # noqa: E402


class RepositoryCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        self.evidence = Path(self.temp.name) / "evidence"
        self.loop = Path(self.temp.name) / "loop"
        self.integrity = Path(self.temp.name) / "integrity"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Tests"], check=True)
        (self.repo / "app.py").write_text("print('ok')\n")
        self.commit()
        self.env = mock.patch.dict(os.environ, {
            "CLAUDE_TEAM_EVIDENCE_DIR": str(self.evidence),
            "TEAM_LOOP_STATE_DIR": str(self.loop),
            "DD_TEST_INTEGRITY_DIR": str(self.integrity),
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def commit(self):
        subprocess.run(["git", "-C", str(self.repo), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "change"], check=True)
        return subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()

    def check(self, code=0, kind="test"):
        with contextlib.redirect_stdout(io.StringIO()):
            return verification.run_check(
                kind, [sys.executable, "-c", f"print('ran'); raise SystemExit({code})"], str(self.repo))

    def gate(self, message, agent="feature-builder", retry=False, cwd=None):
        if "EVIDENCE:" in message and "WORKTREE:" not in message:
            message += f"\nWORKTREE: {self.repo}"
        event = {"cwd": cwd or str(self.repo), "agent_id": "a1", "agent_type": agent,
                 "session_id": "s1", "last_assistant_message": message, "stop_hook_active": retry}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(event))), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            result = evidence_gate.main()
        self.assertEqual(result, 0)
        return output.getvalue()


class VerificationTest(RepositoryCase):
    def test_run_records_real_exit_code(self):
        record = self.check(code=7)
        self.assertEqual(record["exit_code"], 7)
        self.assertEqual(verification.load_record(record["id"])["exit_code"], 7)
        with self.assertRaisesRegex(verification.VerificationError, "exit code 7"):
            verification.validate_checks([record["id"]], verification.snapshot(str(self.repo)))

    def test_finalize_and_validate_final_message(self):
        check = self.check()
        with contextlib.redirect_stdout(io.StringIO()):
            final = verification.finalize([check["id"]], str(self.repo), False)
        validated = verification.validate_final_message(
            f"FINALIZED: {final['id']}\nSTATUS: VERIFIED", str(self.repo))
        self.assertEqual(validated["evidence"], [check["id"]])

    def test_tracked_edit_makes_evidence_stale(self):
        check = self.check()
        (self.repo / "app.py").write_text("print('changed')\n")
        with self.assertRaisesRegex(verification.VerificationError, "stale"):
            verification.validate_checks([check["id"]], verification.snapshot(str(self.repo)))

    def test_untracked_source_makes_evidence_stale(self):
        check = self.check()
        (self.repo / "new.py").write_text("print('new')\n")
        with self.assertRaisesRegex(verification.VerificationError, "stale"):
            verification.validate_checks([check["id"]], verification.snapshot(str(self.repo)))

    def test_mode_change_makes_evidence_stale(self):
        check = self.check()
        (self.repo / "app.py").chmod(0o755)
        with self.assertRaisesRegex(verification.VerificationError, "stale"):
            verification.validate_checks([check["id"]], verification.snapshot(str(self.repo)))

    def test_committing_verified_contents_does_not_make_local_evidence_stale(self):
        (self.repo / "app.py").write_text("print('verified')\n")
        check = self.check()
        self.commit()
        current = verification.snapshot(str(self.repo))
        self.assertTrue(current["clean"])
        self.assertNotEqual(current["head"], check["head"])
        self.assertEqual(verification.validate_checks([check["id"]], current)[0]["id"], check["id"])

    def test_command_cannot_test_one_tree_and_fingerprint_another(self):
        with contextlib.redirect_stdout(io.StringIO()):
            record = verification.run_check("test", [
                sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('changed\\n')"
            ], str(self.repo))
        self.assertEqual(record["command_exit_code"], 0)
        self.assertEqual(record["exit_code"], 2)
        self.assertTrue(record["worktree_changed"])
        with self.assertRaisesRegex(verification.VerificationError, "changed the worktree"):
            verification.validate_checks([record["id"]], verification.snapshot(str(self.repo)))

    def test_dirty_submodule_cannot_be_accepted_as_unchanged(self):
        child = Path(self.temp.name) / "child"
        child.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(child)], check=True)
        subprocess.run(["git", "-C", str(child), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(child), "config", "user.name", "Tests"], check=True)
        (child / "child.py").write_text("print('child')\n")
        subprocess.run(["git", "-C", str(child), "add", "child.py"], check=True)
        subprocess.run(["git", "-C", str(child), "commit", "-qm", "child"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "protocol.file.allow=always",
                        "submodule", "add", "-q", str(child), "vendor/child"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "submodule"], check=True)
        check = self.check()
        (self.repo / "vendor/child/child.py").write_text("print('dirty')\n")
        with self.assertRaisesRegex(verification.VerificationError, "dirty.*submodule"):
            verification.validate_checks([check["id"]], verification.snapshot(str(self.repo)))

    def test_ci_mode_requires_clean_head_and_ci(self):
        check = self.check()
        with contextlib.redirect_stdout(io.StringIO()):
            local = verification.finalize([check["id"]], str(self.repo), False)
        with self.assertRaisesRegex(verification.VerificationError, "requires finalization"):
            verification.validate_final_message(
                f"FINALIZED: {local['id']}", str(self.repo), require_ci=True)
        ci = {"sha": check["head"], "check_runs": [{"name": "tests", "conclusion": "success"}],
              "combined_status": None}
        with mock.patch.object(verification, "github_ci", return_value=ci), \
                contextlib.redirect_stdout(io.StringIO()):
            final = verification.finalize([check["id"]], str(self.repo), True)
        self.assertEqual(verification.validate_final_message(
            f"FINALIZED: {final['id']}", str(self.repo), True)["ci"]["sha"], check["head"])

    def test_ci_mode_rejects_uncommitted_changes(self):
        check = self.check()
        (self.repo / "app.py").write_text("print('dirty')\n")
        with self.assertRaisesRegex(verification.VerificationError, "clean worktree"):
            verification.finalize([check["id"]], str(self.repo), True)

    def test_ci_mode_rejects_evidence_from_an_older_commit(self):
        check = self.check()
        # An empty commit changes HEAD without changing the file fingerprint.
        subprocess.run(["git", "-C", str(self.repo), "commit", "--allow-empty", "-qm", "next"], check=True)
        ci = {"sha": verification.snapshot(str(self.repo))["head"], "check_runs": [{}],
              "combined_status": None}
        with mock.patch.object(verification, "github_ci", return_value=ci), \
                self.assertRaisesRegex(verification.VerificationError, "not final HEAD"):
            verification.finalize([check["id"]], str(self.repo), True)

    def github_ci(self, runs, statuses, state="success"):
        def request(command, **_kwargs):
            if "check-runs" in command[2]:
                return mock.Mock(stdout=json.dumps({"check_runs": runs}))
            return mock.Mock(stdout=json.dumps({"state": state, "statuses": statuses}))

        with mock.patch.object(verification, "git", return_value=mock.Mock(
                stdout="https://github.com/example/repository.git\n")), mock.patch.object(
                verification.subprocess, "run", side_effect=request):
            return verification.github_ci(str(self.repo), "a" * 40)

    def test_ci_rejects_only_neutral_or_skipped_results(self):
        runs = [{"name": "optional", "status": "completed", "conclusion": "neutral"},
                {"name": "skipped", "status": "completed", "conclusion": "skipped"}]
        with self.assertRaisesRegex(verification.VerificationError, "no successful"):
            self.github_ci(runs, [], state="success")

    def test_ci_accepts_real_success_alongside_neutral_results(self):
        runs = [{"name": "tests", "status": "completed", "conclusion": "success"},
                {"name": "optional", "status": "completed", "conclusion": "neutral"}]
        result = self.github_ci(runs, [], state="success")
        self.assertEqual(len(result["check_runs"]), 2)
        legacy = self.github_ci([], [{"state": "success", "context": "tests"}])
        self.assertEqual(legacy["combined_status"], "success")

    def test_ci_reads_failure_on_a_later_check_run_page(self):
        first = [{"name": f"check-{n}", "status": "completed", "conclusion": "success"}
                 for n in range(100)]
        second = [{"name": "late-failure", "status": "completed", "conclusion": "failure"}]

        def request(command, **_kwargs):
            if "check-runs" in command[2]:
                payload = {"check_runs": second, "total_count": 101} if "page=2" in command[2] else {
                    "check_runs": first, "total_count": 101}
                return mock.Mock(stdout=json.dumps(payload))
            return mock.Mock(stdout=json.dumps({"state": "success", "statuses": []}))

        with mock.patch.object(verification, "git", return_value=mock.Mock(
                stdout="git@github.com:example/repository.git\n")), mock.patch.object(
                verification.subprocess, "run", side_effect=request), self.assertRaisesRegex(
                verification.VerificationError, "late-failure"):
            verification.github_ci(str(self.repo), "a" * 40)


class EvidenceGateTest(RepositoryCase):
    def test_prose_is_not_evidence(self):
        output = self.gate("pytest: 20 tests passed")
        self.assertIn("No execution evidence", output)
        self.assertIn('"decision": "block"', output)

    def test_real_current_evidence_passes_from_its_reported_worktree(self):
        check = self.check()
        self.assertEqual(self.gate(f"EVIDENCE: {check['id']}", cwd="/"), "")

    def test_evidence_requires_its_worktree_path(self):
        check = self.check()
        output = self.gate(f"EVIDENCE: {check['id']}\nWORKTREE: /one\nWORKTREE: /two")
        self.assertIn("exactly one", output)

    def test_failed_or_stale_evidence_is_rejected(self):
        failed = self.check(code=1)
        self.assertIn("exit code 1", self.gate(f"EVIDENCE: {failed['id']}"))
        passed = self.check()
        (self.repo / "app.py").write_text("print('later')\n")
        self.assertIn("stale", self.gate(f"EVIDENCE: {passed['id']}"))

    def test_a_structured_blocker_can_return_but_is_not_final_acceptance(self):
        self.assertEqual(self.gate("VERIFICATION BLOCKED: Python is not installed in this checkout"), "")

    def test_vague_prose_is_not_a_blocker(self):
        for message in ("Did not run into any issues", "Any questions?", "Blocked"):
            with self.subTest(message=message):
                self.assertIn('"decision": "block"', self.gate(message))

    def test_retry_does_not_bypass_validation(self):
        self.assertIn('"decision": "block"', self.gate("Everything passed", retry=True))
        check = self.check()
        self.assertEqual(self.gate(f"EVIDENCE: {check['id']}", retry=True), "")
        self.assertEqual(self.gate(
            "VERIFICATION BLOCKED: The test executable is unavailable", retry=True), "")


class TeamLoopTest(RepositoryCase):
    def stop(self, message):
        event = {"session_id": "session", "cwd": str(self.repo), "last_assistant_message": message}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            team_loop.on_stop(event)
        return output.getvalue()

    def test_verified_prose_is_rejected(self):
        output = self.stop("Everything passed\nSTATUS: VERIFIED")
        self.assertIn("Completion rejected", output)
        self.assertIn("exactly one FINALIZED id", output)

    def test_valid_finalization_stops(self):
        check = self.check()
        with contextlib.redirect_stdout(io.StringIO()):
            final = verification.finalize([check["id"]], str(self.repo), False)
        self.assertEqual(self.stop(f"FINALIZED: {final['id']}\nSTATUS: VERIFIED"), "")

    def test_status_quoted_mid_message_is_ignored(self):
        for status in ("VERIFIED", "IN PROGRESS - next: x", "NEEDS YOU - y", "BLOCKED - z"):
            with self.subTest(status=status):
                message = (f"The hook rejects `STATUS: {status}` without proof.\n"
                           f"> STATUS: {status}\n\nThat is all.")
                self.assertEqual(self.stop(message), "")
        self.assertFalse((self.loop / "session.json").exists())

    def test_status_must_start_the_final_line(self):
        self.assertEqual(self.stop("Done. Final: STATUS: VERIFIED"), "")

    def test_bold_status_and_closing_fence_still_count(self):
        output = self.stop("```text\nall good\n**STATUS: IN PROGRESS - next: write tests**\n```\n\n")
        self.assertIn("keep going with: write tests", output)

    def test_content_block_messages_keep_their_lines(self):
        event = {"session_id": "session", "cwd": str(self.repo), "last_assistant_message": [
            {"type": "text", "text": "Quoting `STATUS: VERIFIED` here."},
            {"type": "text", "text": "STATUS: IN PROGRESS - next: build"}]}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            team_loop.on_stop(event)
        self.assertIn("keep going with: build", output.getvalue())

    def test_turn_budget_pauses(self):
        with mock.patch.object(team_loop, "MAX", 1):
            self.assertIn("auto-continue 1/1", self.stop("STATUS: IN PROGRESS - next: one"))
            self.assertIn("paused after 1", self.stop("STATUS: IN PROGRESS - next: two"))

    def test_rejected_verified_claim_while_paused_says_why(self):
        with mock.patch.object(team_loop, "MAX", 0):
            self.stop("STATUS: IN PROGRESS - next: one")
        output = self.stop("Everything passed\nSTATUS: VERIFIED")
        self.assertIn("Team loop is paused", output)
        self.assertIn("Completion rejected", output)
        self.assertIn("exactly one FINALIZED id", output)

    def test_time_budget_pause_keeps_the_turn_count(self):
        self.stop("STATUS: IN PROGRESS - next: one")
        with mock.patch.object(team_loop, "MAX_MINUTES", -1):
            self.assertIn("minutes of automatic work", self.stop("STATUS: IN PROGRESS - next: two"))
        state = team_loop.load("session")
        self.assertTrue(state["paused"])
        self.assertEqual(state["count"], 2)

    def test_corrupt_state_pauses_instead_of_resetting_budget(self):
        self.loop.mkdir(parents=True)
        (self.loop / "session.json").write_text("not json")
        output = self.stop("STATUS: IN PROGRESS - next: keep working")
        self.assertIn("paused", output)
        self.assertIn("unreadable", output)
        self.assertTrue(team_loop.load("session")["paused"])

    def test_concurrent_updates_do_not_lose_turns(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import team_loop; "
                "team_loop.continue_work('concurrent', sys.argv[2])")
        processes = [subprocess.Popen(
            [sys.executable, "-c", code, str(ROOT / "hooks"), f"step-{n}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) for n in range(8)]
        for process in processes:
            _stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(team_loop.load("concurrent")["count"], 8)
        self.assertEqual(list(self.loop.glob(".tmp-*")), [])

    def test_queued_workers_cannot_restart_a_paused_budget(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import team_loop; "
                "team_loop.MAX = 1; team_loop.continue_work('contended', sys.argv[2])")
        processes = [subprocess.Popen(
            [sys.executable, "-c", code, str(ROOT / "hooks"), f"step-{n}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for n in range(3)]
        outputs = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            outputs.append(stdout)
        joined = "\n".join(outputs)
        self.assertEqual(joined.count('"decision": "block"'), 1)
        self.assertIn("paused after 1", joined)
        self.assertIn("Team loop is paused", joined)
        state = team_loop.load("contended")
        self.assertTrue(state["paused"])
        self.assertEqual(state["count"], 2)
        team_loop.clear("contended")
        self.assertEqual(team_loop.load("contended")["count"], 0)



class InstalledInvocation(unittest.TestCase):
    """Run the hooks exactly as settings do: `python3 -I <file>`, outside the hooks directory."""

    def run_hook(self, *args, event=None):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, TEAM_LOOP_STATE_DIR=os.path.join(home, "loop"))
            return subprocess.run(
                [sys.executable, "-I", *args], input=json.dumps(event or {}), cwd=home, env=env,
                capture_output=True, text=True, timeout=30,
            )

    def test_hooks_import_their_sibling_module_under_isolated_mode(self):
        for args in (["evidence_gate.py"], ["team_loop.py", "stop"], ["team_loop.py", "reset"]):
            with self.subTest(hook=args):
                result = self.run_hook(str(ROOT / "hooks" / args[0]), *args[1:])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_gate_blocks_missing_evidence_when_installed(self):
        result = self.run_hook(str(ROOT / "hooks" / "evidence_gate.py"),
                               event={"agent_type": "feature-builder", "last_assistant_message": "done"})
        self.assertEqual(json.loads(result.stdout)["decision"], "block")

    def test_unsupported_verified_claim_is_rejected_when_installed(self):
        result = self.run_hook(str(ROOT / "hooks" / "team_loop.py"), "stop",
                               event={"session_id": "s", "last_assistant_message": "STATUS: VERIFIED"})
        self.assertEqual(json.loads(result.stdout)["decision"], "block")


class TestIntegrityEnforcementTest(RepositoryCase):
    def setUp(self):
        super().setUp()
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n")
        tests_dir = self.repo / "tests"
        tests_dir.mkdir(exist_ok=True)
        (tests_dir / "test_one.py").write_text(
            "import unittest\n"
            "import app\n\n"
            "class OneTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(app.add(2, 3), 5)\n"
        )
        (tests_dir / "test_two.py").write_text(
            "import unittest\n"
            "import app\n\n"
            "class TwoTest(unittest.TestCase):\n"
            "    def test_add_negative(self):\n"
            "        self.assertEqual(app.add(-1, -2), -3)\n"
        )
        subprocess.run(["git", "-C", str(self.repo), "add", "app.py", "tests"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "add tests"], check=True)
        self.base_sha = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()

    def run_test_cmd(self, cmd):
        with contextlib.redirect_stdout(io.StringIO()):
            return verification.run_check("test", cmd, str(self.repo))

    def test_cheating_commands_are_rejected_before_execution(self):
        bad_commands = [
            ["true"],
            ["echo", "ok"],
            [sys.executable, "-c", "print('ok')"],
            ["pytest", "-k", "test_add"],
            ["pytest", "||", "true"],
        ]
        for cmd in bad_commands:
            with self.subTest(cmd=cmd):
                with self.assertRaises(verification.VerificationError):
                    self.run_test_cmd(cmd)
        self.assertEqual(list(self.evidence.glob("*.json")) if self.evidence.exists() else [], [])

    def test_skipped_xfailed_and_zero_test_outputs_are_rejected(self):
        (self.repo / "tests" / "test_skip.py").write_text(
            "import unittest\n\n"
            "class SkipTest(unittest.TestCase):\n"
            "    @unittest.skip('later')\n"
            "    def test_skipped(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        skip_rec = self.run_test_cmd([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"])
        self.assertGreater(skip_rec["test_summary"]["skipped"], 0)
        with self.assertRaisesRegex(verification.VerificationError, "skipped"):
            verification.validate_checks([skip_rec["id"]], verification.snapshot(str(self.repo)))

        (self.repo / "tests" / "test_skip.py").write_text(
            "import unittest\n\n"
            "class XfailTest(unittest.TestCase):\n"
            "    @unittest.expectedFailure\n"
            "    def test_xfail(self):\n"
            "        self.assertEqual(1, 2)\n"
        )
        xfail_rec = self.run_test_cmd([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"])
        self.assertGreater(xfail_rec["test_summary"]["xfailed"], 0)
        with self.assertRaisesRegex(verification.VerificationError, "xfailed"):
            verification.validate_checks([xfail_rec["id"]], verification.snapshot(str(self.repo)))

        (self.repo / "tests" / "test_skip.py").unlink()
        zero_rec = self.run_test_cmd(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "nomatch_*.py"]
        )
        self.assertTrue(zero_rec["test_summary"]["empty_run"])
        with self.assertRaises(verification.VerificationError):
            verification.validate_checks([zero_rec["id"]], verification.snapshot(str(self.repo)))

        zero_ok_rec = dict(zero_rec, exit_code=0, command_exit_code=0)
        verification.write_record(zero_ok_rec)
        with self.assertRaisesRegex(verification.VerificationError, "zero tests ran|empty"):
            verification.validate_checks([zero_ok_rec["id"]], verification.snapshot(str(self.repo)))

    def test_scoped_single_file_run_passes_gate_but_rejected_at_finalize(self):
        scoped_rec = self.run_test_cmd([sys.executable, "-B", "-m", "unittest", "tests/test_one.py"])
        self.assertTrue(scoped_rec["test_summary"]["scoped"])
        self.assertEqual(self.gate(f"EVIDENCE: {scoped_rec['id']}"), "")
        with self.assertRaisesRegex(verification.VerificationError, "scoped|full-suite"):
            verification.finalize([scoped_rec["id"]], str(self.repo), False)

        full_rec = self.run_test_cmd([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"])
        self.assertFalse(full_rec["test_summary"]["scoped"])
        with contextlib.redirect_stdout(io.StringIO()):
            final = verification.finalize([full_rec["id"]], str(self.repo), False)
        self.assertTrue(final["test_integrity"]["ok"])
        self.assertEqual(final["test_integrity"]["base_sha"], self.base_sha)

    def test_weakened_diff_rejected_in_evidence_gate_finalize_and_team_loop(self):
        test_file = self.repo / "tests" / "test_one.py"
        test_file.write_text(
            "import unittest\n"
            "import app\n\n"
            "class OneTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertTrue(True)\n"
        )
        ev = self.run_test_cmd([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"])

        # 1. evidence_gate rejects weakened diff even with passing EVIDENCE, citing file:line.
        gate_out = self.gate(f"EVIDENCE: {ev['id']}")
        self.assertIn('"decision": "block"', gate_out)
        self.assertIn("tests/test_one.py:6", gate_out)

        # 2. evidence_gate also rejects VERIFICATION BLOCKED when weakened tests exist in worktree/cwd.
        blocker_out = self.gate("VERIFICATION BLOCKED: test runner timed out on CI worker")
        self.assertIn('"decision": "block"', blocker_out)
        self.assertIn("tests/test_one.py:6", blocker_out)

        # 3. evidence_gate detects committed weakening via record_subagent_base.
        test_integrity.record_subagent_base("a1", str(self.repo), self.base_sha)
        subprocess.run(["git", "-C", str(self.repo), "add", "tests/test_one.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "weaken test"], check=True)
        ev_committed = self.run_test_cmd([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"])
        committed_gate = self.gate(f"EVIDENCE: {ev_committed['id']}")
        self.assertIn('"decision": "block"', committed_gate)
        self.assertIn("tests/test_one.py:6", committed_gate)

        # 4. finalize --base rejects committed weakening with file:line details.
        with self.assertRaisesRegex(verification.VerificationError, r"tests/test_one\.py:6"):
            verification.finalize([ev_committed["id"]], str(self.repo), False, base_sha=self.base_sha)

        # 5. team_loop surfaces test-integrity failure cleanly when FINALIZED record's override is revoked.
        clean_op_env = {k: v for k, v in os.environ.items() if k not in test_integrity.AGENT_ENV_MARKERS}
        with mock.patch.dict(os.environ, clean_op_env, clear=True):
            ov = test_integrity.grant_override(
                str(self.repo),
                ["tests/test_one.py"],
                "intentional spec update",
                base_sha=self.base_sha,
            )
        with contextlib.redirect_stdout(io.StringIO()):
            final = verification.finalize([ev_committed["id"]], str(self.repo), False, base_sha=self.base_sha)
        test_integrity.revoke_override(str(self.repo), ov["id"])
        event = {
            "session_id": "s-integrity",
            "cwd": str(self.repo),
            "last_assistant_message": f"FINALIZED: {final['id']}\nSTATUS: VERIFIED",
        }
        with contextlib.redirect_stdout(io.StringIO()) as out:
            team_loop.on_stop(event)
        loop_out = out.getvalue()
        self.assertIn('"decision": "block"', loop_out)
        self.assertIn("tests/test_one.py:6", loop_out)

    def test_override_authorized_diff_passes_finalize_and_cli_base(self):
        test_file = self.repo / "tests" / "test_one.py"
        test_file.write_text(
            "import unittest\n"
            "import app\n\n"
            "class OneTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertTrue(app.add(2, 3) > 0)\n"
        )
        subprocess.run(["git", "-C", str(self.repo), "add", "tests/test_one.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "intentional weakening"], check=True)
        ev = self.run_test_cmd([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"])

        clean_op_env = {k: v for k, v in os.environ.items() if k not in test_integrity.AGENT_ENV_MARKERS}
        with mock.patch.dict(os.environ, clean_op_env, clear=True):
            ov = test_integrity.grant_override(
                str(self.repo),
                ["tests/test_one.py"],
                "approved tolerance change",
                base_sha=self.base_sha,
            )
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = verification.main(
                ["finalize", "--evidence", ev["id"], "--cwd", str(self.repo), "--base", self.base_sha]
            )
        self.assertEqual(rc, 0)
        final_id = verification.FINALIZED.search(out.getvalue()).group(1)
        record = verification.load_record(final_id)
        self.assertTrue(record["test_integrity"]["ok"])
        self.assertEqual(record["test_integrity"]["base_sha"], self.base_sha)
        self.assertEqual(record["test_integrity"]["active_overrides"], [ov["id"]])
        self.assertGreaterEqual(record["test_integrity"]["overridden_count"], 1)

        validated = verification.validate_final_message(
            f"FINALIZED: {final_id}\nSTATUS: VERIFIED", str(self.repo)
        )
        self.assertEqual(validated["id"], final_id)

    def test_synthetic_testless_repo_preserves_passthrough(self):
        plain = Path(self.temp.name) / "plain"
        plain.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(plain)], check=True)
        subprocess.run(["git", "-C", str(plain), "config", "user.email", "t@e.invalid"], check=True)
        subprocess.run(["git", "-C", str(plain), "config", "user.name", "T"], check=True)
        (plain / "lib.py").write_text("X = 1\n")
        subprocess.run(["git", "-C", str(plain), "add", "lib.py"], check=True)
        subprocess.run(["git", "-C", str(plain), "commit", "-qm", "init"], check=True)

        with contextlib.redirect_stdout(io.StringIO()):
            rec = verification.run_check("test", [sys.executable, "-c", "print('synthetic')"], str(plain))
            final = verification.finalize([rec["id"]], str(plain), False)
        self.assertTrue(final["test_integrity"]["ok"])
        self.assertEqual(rec["test_summary"]["runner"], "synthetic")


if __name__ == "__main__":
    unittest.main()
