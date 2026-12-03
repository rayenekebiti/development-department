import copy
import json
import unittest

from optimize.schemas import (
    CAMPAIGN_BUDGET_DIMENSIONS,
    MAX_TOKEN_COUNT,
    SchemaError,
    check_budget,
    load_json_object,
    validate_run_record,
    validate_token_usage,
)


MISSING = {"state": "NOT_RECORDED", "reason": "synthetic_missing"}


def synthetic_run(run_id="run-a", outcome="accepted"):
    return {
        "schema": "offline-run/v1",
        "run_id": run_id,
        "task_id": "synthetic-task-a",
        "task_class": "synthetic-class",
        "config_version": "synthetic-config-v1",
        "configuration_sha256": "0" * 64,
        "arm": "control",
        "split": "analysis",
        "repository": MISSING,
        "base_commit": "a" * 40,
        "final_commit": "b" * 40,
        "agents": [],
        "agent_events": [],
        "model": "synthetic-model",
        "effort": "medium",
        "usage_ids": ["usage-" + run_id],
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:00:01Z",
        "duration_ms": 1000,
        "delegations": 0,
        "retries": 0,
        "verification_ids": ["synthetic-verification"],
        "finalization_ids": ["synthetic-finalization"],
        "ci": {"outcome": "PASS", "checked_commit": "b" * 40},
        "acceptance": {"outcome": outcome.upper(), "evidence_ids": ["synthetic-acceptance"]},
        "outcome": outcome,
        "human_interventions": 0,
        "later_defects": 0,
        "missing_data": [],
    }


def synthetic_usage(run_id="run-a", usage_id=None):
    return {
        "schema": "offline-token-usage/v1",
        "usage_id": usage_id or "usage-" + run_id,
        "run_id": run_id,
        "scope": "run",
        "fresh_input_tokens": 1000,
        "output_tokens": 200,
        "cache_read_tokens": 300,
        "cache_write_tokens": 400,
        "pricing": {
            "version": "synthetic-pricing-v1",
            "currency": "USD",
            "fresh_input_per_million": "3.50",
            "output_per_million": "15.00",
            "cache_read_per_million": "0.35",
            "cache_write_per_million": "4.375",
        },
        "agent": {"state": "NOT_APPLICABLE", "reason": "run_scope"},
        "retry_id": MISSING,
        "attempt": MISSING,
        "workflow_phase": "implementation",
        "invocation_id": "synthetic-invocation",
    }


class JsonTests(unittest.TestCase):
    def test_loads_object_and_canonical_validation_copies(self):
        source = synthetic_run()
        validated = validate_run_record(source)
        self.assertIsNot(validated, source)
        self.assertEqual(validated["schema"], "offline-run/v1")
        self.assertEqual(load_json_object(json.dumps(source))["run_id"], "run-a")

    def test_rejects_malformed_nonobject_and_duplicate_keys_without_echo(self):
        for text in ('{"run_id":', '[]', 'null', '{"a": 1, "a": 2}', '{"x": NaN}'):
            with self.subTest(text=text):
                with self.assertRaises(SchemaError) as caught:
                    load_json_object(text)
                self.assertNotIn("run-a", str(caught.exception))
                self.assertNotIn("NaN", str(caught.exception))

    def test_unknown_fields_wrong_version_and_sensitive_fields_are_rejected(self):
        for key, value in (("extra", 1), ("prompt", "synthetic secret"), ("url", "https://invalid.example")):
            record = synthetic_run()
            record[key] = value
            with self.subTest(key=key), self.assertRaises(SchemaError):
                validate_run_record(record)
        record = synthetic_run()
        record["schema"] = "offline-run/v2"
        with self.assertRaises(SchemaError):
            validate_run_record(record)

    def test_ci_commit_mismatch_is_missing_and_acceptance_outcome_must_match_run(self):
        record = synthetic_run()
        record["ci"]["checked_commit"] = "c" * 40
        validated = validate_run_record(record)
        self.assertEqual(validated["ci"]["checked_commit"], "c" * 40)
        self.assertIn("ci", validated["missing_data"])
        record = synthetic_run()
        record["acceptance"]["outcome"] = "REJECTED"
        with self.assertRaises(SchemaError):
            validate_run_record(record)

    def test_optional_measurements_become_explicit_missing_not_zero(self):
        record = synthetic_run()
        for key in ("duration_ms", "retries", "human_interventions", "acceptance"):
            del record[key]
        validated = validate_run_record(record)
        for key in ("duration_ms", "retries", "human_interventions", "acceptance"):
            self.assertEqual(validated[key]["state"], "NOT_RECORDED")
        self.assertIn("timing", validated["missing_data"])
        self.assertIn("retries", validated["missing_data"])


class TokenSchemaTests(unittest.TestCase):
    def test_token_boundaries_and_canonical_names(self):
        record = synthetic_usage()
        for key in ("fresh_input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
            for value in (0, MAX_TOKEN_COUNT):
                changed = synthetic_usage()
                changed[key] = value
                self.assertEqual(validate_token_usage(changed)[key], value)

    def test_invalid_counts_and_missing_cache_read_price_are_rejected(self):
        for value in (-1, MAX_TOKEN_COUNT + 1, True, 1.0, "1"):
            record = synthetic_usage()
            record["fresh_input_tokens"] = value
            with self.subTest(value=value), self.assertRaises(SchemaError):
                validate_token_usage(record)
        record = synthetic_usage()
        del record["pricing"]["cache_read_per_million"]
        with self.assertRaises(SchemaError):
            validate_token_usage(record)

    def test_cache_creation_is_only_an_input_alias_for_cache_write(self):
        record = synthetic_usage()
        record["cache_creation_tokens"] = record.pop("cache_write_tokens")
        validated = validate_token_usage(record)
        self.assertEqual(validated["cache_write_tokens"], 400)
        self.assertNotIn("cache_creation_tokens", validated)
        record = synthetic_usage()
        record["cache_creation_tokens"] = 400
        with self.assertRaises(SchemaError):
            validate_token_usage(record)

    def test_agent_scope_requires_genuine_identity_and_classification(self):
        record = synthetic_usage()
        record["scope"] = "agent"
        with self.assertRaises(SchemaError):
            validate_token_usage(record)
        record["agent"] = {"agent_id": "synthetic-agent", "role": "builder", "classification": "subagent"}
        self.assertEqual(validate_token_usage(record)["agent"]["classification"], "subagent")

    def test_retry_and_attempt_must_be_paired(self):
        record = synthetic_usage()
        record["retry_id"] = "synthetic-retry"
        with self.assertRaises(SchemaError):
            validate_token_usage(record)
        record["attempt"] = 2
        self.assertEqual(validate_token_usage(record)["attempt"], 2)


class CampaignBudgetTests(unittest.TestCase):
    def measured(self):
        return {
            "analyzer_calls": 2,
            "experiments": 1,
            "parallel_runs": 1,
            "retries": 1,
            "wall_seconds": 10,
            "estimated_cost_micros": 100,
        }

    def limits(self):
        return {
            "analyzer_calls": 2,
            "experiments": 1,
            "parallel_runs": 1,
            "retries": 1,
            "wall_seconds": 10,
            "estimated_cost_micros": 100,
        }

    def test_required_dimensions_and_inclusive_boundaries(self):
        self.assertEqual(CAMPAIGN_BUDGET_DIMENSIONS, (
            "analyzer_calls", "experiments", "parallel_runs", "retries", "wall_seconds", "estimated_cost_micros"
        ))
        result = check_budget(self.measured(), self.limits())
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["real_campaign_confirmation"], "REQUIRED_SEPARATELY")

    def test_each_dimension_independently_exceeds(self):
        for key in CAMPAIGN_BUDGET_DIMENSIONS:
            measured = self.measured()
            measured[key] += 1
            with self.subTest(key=key):
                result = check_budget(measured, self.limits())
                self.assertEqual(result["status"], "FAIL")
                self.assertEqual(result["exceeded"], [key])

    def test_missing_extra_negative_and_boolean_budget_values_rejected(self):
        for key in CAMPAIGN_BUDGET_DIMENSIONS:
            limits = self.limits()
            del limits[key]
            with self.subTest(key=key), self.assertRaises(SchemaError):
                check_budget(self.measured(), limits)
        limits = self.limits()
        limits["extra"] = 1
        with self.assertRaises(SchemaError):
            check_budget(self.measured(), limits)
        limits = self.limits()
        limits["retries"] = True
        with self.assertRaises(SchemaError):
            check_budget(self.measured(), limits)

    def test_real_campaign_is_never_an_execution_path(self):
        with self.assertRaises(SchemaError):
            check_budget(self.measured(), self.limits(), real_campaign=True)
        with self.assertRaises(SchemaError):
            check_budget(self.measured(), self.limits(), real_campaign=True, operator_confirmed=True)


if __name__ == "__main__":
    unittest.main()
