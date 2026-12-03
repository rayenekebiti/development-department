import copy
import json
import unittest

from optimize.adapters import canonical_token_usage, verification_to_fragment
from optimize.schemas import SchemaError, validate_token_usage
from optimize.tests.test_schemas import synthetic_usage


OMITTED = ["command", "cwd", "root", "output_tail", "repository_identity", "urls"]


def synthetic_check():
    return {
        "version": 1,
        "record_type": "check",
        "id": "a" * 32,
        "kind": "test",
        "command": "synthetic-command-canary https://command.invalid",
        "cwd": "/synthetic/cwd-canary",
        "started_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:00:01+00:00",
        "duration_ms": 1000,
        "command_exit_code": 0,
        "exit_code": 0,
        "worktree_changed": False,
        "output_tail": "synthetic-output-canary",
        "root": "/synthetic/root-canary",
        "head": "b" * 40,
        "tree_hash": "c" * 64,
        "clean": True,
    }


def synthetic_final():
    return {
        "version": 1,
        "record_type": "final",
        "id": "d" * 32,
        "created_at": "2026-01-01T00:00:02+00:00",
        "evidence": ["a" * 32],
        "ci_required": True,
        "ci": {
            "repository": "synthetic/repository-canary",
            "sha": "b" * 40,
            "verified_at": "2026-01-01T00:00:02+00:00",
            "check_runs": [{
                "name": "synthetic-ci-name",
                "conclusion": "success",
                "url": "https://ci.invalid/canary",
            }],
            "combined_status": "success",
        },
        "root": "/synthetic/root-canary",
        "head": "b" * 40,
        "tree_hash": "c" * 64,
        "clean": True,
    }


def assert_no_canaries(test, value):
    encoded = json.dumps(value, sort_keys=True)
    for canary in ("command-canary", "cwd-canary", "root-canary", "output-canary", "repository-canary", "ci.invalid", "https://"):
        test.assertNotIn(canary, encoded)


class VerificationAdapterTests(unittest.TestCase):
    def test_check_fragment_allowlist_and_acceptance_distinction(self):
        fragment = verification_to_fragment(synthetic_check())
        self.assertEqual(fragment["schema"], "verification-fragment/v1")
        self.assertEqual(fragment["record_type"], "check")
        self.assertEqual(fragment["evidence_id"], "a" * 32)
        self.assertEqual(fragment["outcome"], "PASS")
        self.assertEqual(fragment["omitted_fields"], OMITTED)
        self.assertEqual(fragment["acceptance_correlation"], "NOT_ESTABLISHED")
        self.assertNotIn("task_acceptance", fragment)
        assert_no_canaries(self, fragment)

    def test_final_fragment_sanitizes_nested_ci_and_keeps_linkage(self):
        fragment = verification_to_fragment(synthetic_final())
        self.assertEqual(fragment["finalization_id"], "d" * 32)
        self.assertEqual(fragment["evidence_ids"], ["a" * 32])
        self.assertEqual(fragment["ci"], {"required": True, "sha": "b" * 40, "status": "PASS"})
        self.assertEqual(fragment["omitted_fields"], OMITTED)
        self.assertEqual(fragment["acceptance_correlation"], "NOT_ESTABLISHED")
        assert_no_canaries(self, fragment)

    def test_failed_and_unknown_ci_remain_distinct(self):
        record = synthetic_check()
        record["exit_code"] = 2
        self.assertEqual(verification_to_fragment(record)["outcome"], "FAIL")
        record = synthetic_final()
        record["ci"] = None
        self.assertEqual(verification_to_fragment(record)["ci"]["status"], "UNKNOWN")
        record = synthetic_final()
        record["ci"]["check_runs"][0]["conclusion"] = "failure"
        self.assertEqual(verification_to_fragment(record)["ci"]["status"], "FAIL")

    def test_ci_pass_requires_complete_acceptable_checks_and_positive_success(self):
        record = synthetic_final()
        record["ci"]["check_runs"].append({
            "name": "synthetic-pending", "conclusion": None, "url": "https://ci.invalid/pending",
        })
        self.assertEqual(verification_to_fragment(record)["ci"]["status"], "UNKNOWN")

        record = synthetic_final()
        record["ci"]["check_runs"].append({
            "name": "synthetic-neutral", "conclusion": "neutral", "url": "https://ci.invalid/neutral",
        })
        self.assertEqual(verification_to_fragment(record)["ci"]["status"], "PASS")

        record = synthetic_final()
        record["ci"]["check_runs"].append({
            "name": "synthetic-second-success", "conclusion": "success", "url": "https://ci.invalid/success",
        })
        self.assertEqual(verification_to_fragment(record)["ci"]["status"], "PASS")

        record = synthetic_final()
        record["ci"]["check_runs"] = []
        self.assertEqual(verification_to_fragment(record)["ci"]["status"], "UNKNOWN")

        record = synthetic_final()
        record["ci"]["check_runs"][0]["conclusion"] = "neutral"
        self.assertEqual(verification_to_fragment(record)["ci"]["status"], "UNKNOWN")

        record = synthetic_final()
        record["ci"]["check_runs"][0]["conclusion"] = "unrecognized"
        self.assertEqual(verification_to_fragment(record)["ci"]["status"], "UNKNOWN")

    def test_negative_signal_exit_is_a_valid_failed_check(self):
        record = synthetic_check()
        record["exit_code"] = -9
        record["command_exit_code"] = -9
        self.assertEqual(verification_to_fragment(record)["outcome"], "FAIL")

    def test_rejects_malformed_unknown_version_fields_and_bad_ci(self):
        for record in (None, [], {"version": 2}, {**synthetic_check(), "unknown": 1}):
            with self.subTest(record=type(record)), self.assertRaises(SchemaError):
                verification_to_fragment(record)
        record = synthetic_final()
        record["ci"]["check_runs"][0]["unexpected"] = "synthetic"
        with self.assertRaises(SchemaError):
            verification_to_fragment(record)
        record = synthetic_check()
        del record["head"]
        with self.assertRaises(SchemaError):
            verification_to_fragment(record)

    def test_fixed_errors_do_not_echo_rejected_canaries(self):
        record = synthetic_check()
        record["version"] = "sensitive-version-canary"
        with self.assertRaises(SchemaError) as caught:
            verification_to_fragment(record)
        self.assertNotIn("sensitive-version-canary", str(caught.exception))


class CanonicalTokenBoundaryTests(unittest.TestCase):
    def test_only_calls_canonical_validator(self):
        text = json.dumps(synthetic_usage())
        self.assertEqual(canonical_token_usage(text), validate_token_usage(synthetic_usage()))

    def test_rejects_duplicate_keys_provider_shape_and_acceptance_fields(self):
        with self.assertRaises(SchemaError):
            canonical_token_usage('{"schema":"offline-token-usage/v1","schema":"offline-token-usage/v1"}')
        with self.assertRaises(SchemaError):
            canonical_token_usage(json.dumps({"provider": "synthetic-provider", "usage": {}}))
        record = synthetic_usage()
        record["acceptance_correlation"] = "ESTABLISHED"
        with self.assertRaises(SchemaError):
            canonical_token_usage(json.dumps(record))


if __name__ == "__main__":
    unittest.main()
