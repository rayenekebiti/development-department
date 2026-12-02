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
import verification  # noqa: E402


class RepositoryCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        self.evidence = Path(self.temp.name) / "evidence"
        self.loop = Path(self.temp.name) / "loop"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Tests"], check=True)
        (self.repo / "app.py").write_text("print('ok')\n")
        self.commit()
        self.env = mock.patch.dict(os.environ, {
            "CLAUDE_TEAM_EVIDENCE_DIR": str(self.evidence),
            "TEAM_LOOP_STATE_DIR": str(self.loop),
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

    def gate(self, message, agent="feature-builder"):
        event = {"cwd": str(self.repo), "agent_id": "a1", "agent_type": agent,
                 "session_id": "s1", "last_assistant_message": message, "stop_hook_active": False}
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


class EvidenceGateTest(RepositoryCase):
    def test_prose_is_not_evidence(self):
        output = self.gate("pytest: 20 tests passed")
        self.assertIn("No execution evidence", output)
        self.assertIn('"decision": "block"', output)

    def test_real_current_evidence_passes(self):
        check = self.check()
        self.assertEqual(self.gate(f"EVIDENCE: {check['id']}"), "")

    def test_failed_or_stale_evidence_is_rejected(self):
        failed = self.check(code=1)
        self.assertIn("exit code 1", self.gate(f"EVIDENCE: {failed['id']}"))
        passed = self.check()
        (self.repo / "app.py").write_text("print('later')\n")
        self.assertIn("stale", self.gate(f"EVIDENCE: {passed['id']}"))

    def test_a_blocker_can_return_but_is_not_final_acceptance(self):
        self.assertEqual(self.gate("Could not run tests: Python is not installed"), "")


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

    def test_turn_budget_pauses(self):
        with mock.patch.object(team_loop, "MAX", 1):
            self.assertIn("auto-continue 1/1", self.stop("STATUS: IN PROGRESS - next: one"))
            self.assertIn("paused after 1", self.stop("STATUS: IN PROGRESS - next: two"))


if __name__ == "__main__":
    unittest.main()
