"""Deterministic acceptance regressions using only explicitly synthetic data.

No record in this module is genuine telemetry.  The tests exercise offline
validation and comparison only; they never invoke a model, network, Docker,
subprocess campaign, or external service.
"""
import copy
from decimal import Decimal
import io
import json
from pathlib import Path
import random
import contextlib
import tempfile
import unittest
from unittest import mock

from optimize.adapters import verification_to_fragment
from optimize.aggregation import aggregate_arm, check_run_budget
from optimize.candidates import INTERVENTION_CLASSES, build_candidate
from optimize.experiments import (
    compare_experiment,
    rehash_report,
    stage_manifest,
    write_artifacts,
    write_staged_artifacts,
)
from optimize.manifests import freeze_manifest, validate_controlled_compare
from optimize.schemas import (
    BUDGET_DIMENSIONS,
    SchemaError,
    load_json_object,
    validate_run_record,
)
from optimize.tests.test_candidates import (
    synthetic_candidate_manifest,
    synthetic_hypothesis,
)
from optimize.tests.test_experiments import SyntheticExperiment
from optimize.tests.test_manifests import synthetic_manifest
from optimize.tests.test_schemas import MISSING, synthetic_run, synthetic_usage


VALID_PARAMETERS = {
    "routing_conditions": {"routing_policy_id": "routing-a"},
    "conditional_invocation": {"condition_id": "condition-a", "enabled": False},
    "model_selection": {"role": "worker", "model_id": "model-b"},
    "reasoning_effort": {"role": "worker", "effort": "medium"},
    "skill_loading": {"role": "worker", "skill_id": "skill-a", "enabled": False},
    "delegation_handoff": {"handoff_policy_id": "handoff-a", "max_delegations": 2},
    "context_inclusion": {"context_section_id": "context-a", "enabled": False},
    "verbosity": {"role": "worker", "level": "concise"},
    "retrieval_scope": {"retrieval_policy_id": "retrieval-a", "max_results": 4},
    "retry_escalation": {
        "retry_policy_id": "retry-a", "max_retries": 2,
        "escalation_model_id": "model-b",
    },
    "stable_prompt_prefix_caching": {"cache_policy_id": "cache-a", "enabled": True},
}


class StrictInputAcceptanceTests(unittest.TestCase):
    def test_nested_duplicate_keys_and_wrong_nested_types_are_rejected(self):
        with self.assertRaises(SchemaError) as caught:
            load_json_object('{"synthetic":{"duplicate":1,"duplicate":2}}')
        self.assertEqual(str(caught.exception), "DUPLICATE_OBJECT_KEY")

        mutations = (
            ("agents", {}),
            ("usage_ids", "usage-run-a"),
            ("duration_ms", True),
            ("acceptance", []),
            ("missing_data", "usage"),
        )
        for key, value in mutations:
            with self.subTest(key=key):
                record = synthetic_run()
                record[key] = value
                with self.assertRaises(SchemaError) as caught:
                    validate_run_record(record)
                self.assertTrue(str(caught.exception))
                self.assertNotIn("synthetic", str(caught.exception).lower())

    def test_missing_outcome_is_explicit_and_never_counted_as_accepted(self):
        record = synthetic_run(outcome="accepted")
        record["outcome"] = {
            "state": "NOT_RECORDED", "reason": "synthetic_outcome_missing",
        }
        record["acceptance"] = copy.deepcopy(MISSING)
        validated = validate_run_record(record)
        self.assertEqual(validated["outcome"]["state"], "NOT_RECORDED")
        self.assertIn("outcome", validated["missing_data"])

        result = aggregate_arm([record], [synthetic_usage()])
        self.assertEqual(result["accepted_count"], 0)
        self.assertEqual(result["missing_data"]["outcome"], 1)
        self.assertIsNone(result["tokens_per_accepted"])
        self.assertFalse(any(result["outcome_counts"].values()))


class AggregationAcceptanceTests(unittest.TestCase):
    def test_declared_but_absent_usage_makes_the_whole_arm_incomplete(self):
        run = synthetic_run()
        run["usage_ids"] = ["usage-run-a", "synthetic-missing-retry-usage"]
        result = aggregate_arm([run], [synthetic_usage()])
        self.assertFalse(result["usage_complete"])
        self.assertEqual(result["missing_data"]["usage"], 1)
        self.assertTrue(all(value is None for value in result["token_totals"].values()))
        self.assertIsNone(result["total_cost"])
        self.assertEqual(result["fact_labels"]["total_tokens"], "UNKNOWN")

    def test_agent_usage_must_match_an_agent_declared_on_the_run(self):
        run = synthetic_run()
        run["agents"] = [
            {"agent_id": "synthetic-declared-lead", "role": "team-lead", "classification": "lead"},
        ]
        usage = synthetic_usage()
        usage.update(
            scope="agent",
            agent={
                "agent_id": "synthetic-invented-agent",
                "role": "builder",
                "classification": "subagent",
            },
        )
        with self.assertRaises(SchemaError):
            aggregate_arm([run], [usage])

    def test_declared_agents_without_agent_usage_never_receive_inferred_tokens(self):
        run = synthetic_run()
        run["agents"] = [
            {"agent_id": "synthetic-lead", "role": "team-lead", "classification": "lead"},
            {"agent_id": "synthetic-worker", "role": "builder", "classification": "subagent"},
        ]
        result = aggregate_arm([run], [synthetic_usage()])
        self.assertEqual(result["token_totals"]["total_tokens"], 1900)
        self.assertEqual(result["agent_totals"], {"lead": None, "subagent": None, "by_agent": {}})
        self.assertEqual(result["fact_labels"]["agent_totals"], "UNKNOWN")
        self.assertEqual(result["missing_data"]["agent_attribution"], 1)

    def test_tiny_decimal_prices_do_not_round_categories_to_zero(self):
        usage = synthetic_usage()
        usage.update(
            fresh_input_tokens=1,
            output_tokens=1,
            cache_read_tokens=1,
            cache_write_tokens=1,
        )
        usage["pricing"].update(
            fresh_input_per_million="0.0000001",
            output_per_million="0.0000002",
            cache_read_per_million="0.0000003",
            cache_write_per_million="0.0000004",
        )
        result = aggregate_arm([synthetic_run()], [usage])
        self.assertEqual(result["token_totals"]["total_tokens"], 4)
        self.assertEqual(result["total_cost"], "0.000000000001")

    def test_order_independence_survives_repeated_shuffles_and_mixed_outcomes(self):
        outcomes = ("accepted", "rejected", "failed", "abandoned", "timed_out")
        runs = []
        usage = []
        for index, outcome in enumerate(outcomes):
            run = synthetic_run("synthetic-order-%d" % index, outcome)
            run.update(
                duration_ms=100 + index * 25,
                retries=index,
                human_interventions=index * 2,
            )
            runs.append(run)
            usage.append(synthetic_usage(run["run_id"]))
        expected = aggregate_arm(runs, usage)
        for seed in range(6):
            shuffled_runs = copy.deepcopy(runs)
            shuffled_usage = copy.deepcopy(usage)
            random.Random(seed).shuffle(shuffled_runs)
            random.Random(seed + 100).shuffle(shuffled_usage)
            with self.subTest(seed=seed):
                self.assertEqual(aggregate_arm(shuffled_runs, shuffled_usage), expected)

    def test_every_run_budget_has_an_inclusive_boundary_and_independent_exceedance(self):
        accepted = synthetic_run("synthetic-budget-accepted")
        accepted.update(duration_ms=100, retries=1, human_interventions=3)
        failed = synthetic_run("synthetic-budget-failed", "failed")
        failed.update(duration_ms=200, retries=2, human_interventions=4)
        aggregate = aggregate_arm(
            [accepted, failed],
            [synthetic_usage(accepted["run_id"]), synthetic_usage(failed["run_id"])],
        )
        limits = {
            "total_tokens": 3800,
            "cost": "0.01671",
            "wall_time_ms": 300,
            "human_interventions": 7,
            "retries": 3,
            "failures": 1,
        }
        self.assertEqual(check_run_budget(aggregate, limits)["status"], "PASS")
        for key in BUDGET_DIMENSIONS:
            reduced = copy.deepcopy(limits)
            if key == "cost":
                reduced[key] = str(Decimal(reduced[key]) - Decimal("0.000001"))
            else:
                reduced[key] -= 1
            with self.subTest(key=key):
                checked = check_run_budget(aggregate, reduced)
                self.assertEqual(checked["status"], "FAIL")
                self.assertEqual(checked["exceeded"], [key])


class CandidateAcceptanceTests(unittest.TestCase):
    def test_every_class_rejects_control_prompt_path_and_permission_injection(self):
        forbidden = (
            "raw_prompt", "source", "code", "path", "permissions",
            "evaluator_sha256", "test_sha256", "ci", "verification",
            "token_accounting", "failure_inclusion", "threshold", "frozen_baseline",
        )
        self.assertEqual(set(VALID_PARAMETERS), set(INTERVENTION_CLASSES))
        for name, parameters in VALID_PARAMETERS.items():
            for key in forbidden:
                with self.subTest(intervention=name, key=key):
                    hypothesis = synthetic_hypothesis(name, copy.deepcopy(parameters))
                    hypothesis["intervention"]["parameters"][key] = "synthetic-forbidden-change"
                    with self.assertRaises(SchemaError) as caught:
                        build_candidate(hypothesis, synthetic_candidate_manifest())
                    self.assertEqual(str(caught.exception), "UNKNOWN_FIELD")

    def test_measurement_and_decision_controls_cannot_be_disabled_as_invocations(self):
        for category in (
            "evaluator", "tests", "ci", "verification", "permissions",
            "token_accounting", "failure_inclusion", "threshold", "frozen_baseline",
        ):
            with self.subTest(category=category):
                manifest = synthetic_candidate_manifest()
                manifest["conditions"]["condition-a"]["category"] = category
                with self.assertRaises(SchemaError) as caught:
                    build_candidate(synthetic_hypothesis(), manifest)
                self.assertEqual(str(caught.exception), "CANDIDATE_SAFETY_FLOOR")

    def test_freezing_a_manifest_does_not_bypass_sensitive_role_floors(self):
        manifest = synthetic_manifest()
        manifest["agents"]["security-reviewer"]["allowed_models"].append("model-b")
        manifest["agents"]["security-reviewer"]["model_strength_order"] = ["model-b", "model-a"]
        manifest["candidate"] = {
            "validation_status": "UNVALIDATED",
            "intervention": {
                "class": "model_selection",
                "parameters": {"role": "security-reviewer", "model_id": "model-b"},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SchemaError):
                freeze_manifest(manifest, Path(directory) / "manifest.json")

    def test_freezing_a_manifest_rejects_path_like_candidate_identifiers(self):
        manifest = synthetic_manifest()
        manifest["conditions"] = {
            "condition-a": {"enabled": True, "protected": False, "category": "general"},
        }
        manifest["candidate"]["intervention"]["parameters"]["condition_id"] = "../../synthetic-secret"
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SchemaError):
                freeze_manifest(manifest, Path(directory) / "manifest.json")


class FrozenControlAcceptanceTests(unittest.TestCase):
    def test_every_frozen_control_is_covered_by_tamper_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            frozen = freeze_manifest(synthetic_manifest(), Path(directory) / "manifest.json")
        mutations = (
            ("base_commit", lambda value: value.update(base_commit="0" * 40)),
            ("agent", lambda value: value.update(agent_sha256="0" * 64)),
            ("settings", lambda value: value.update(settings_sha256="0" * 64)),
            ("tools", lambda value: value["tools"]["tool-a"].update(version="2")),
            ("verification", lambda value: value["verification"].update(runner_sha256="0" * 64)),
            ("dataset", lambda value: value["dataset"].update(version="synthetic-other")),
            ("evaluator", lambda value: value["dataset"].update(evaluator_sha256="0" * 64)),
            ("tests", lambda value: value["dataset"].update(test_sha256="0" * 64)),
            ("token", lambda value: value["token_accounting"].update(accounting_version="2")),
            ("pricing", lambda value: value["token_accounting"].update(pricing_version="other")),
            ("threshold", lambda value: value["thresholds"].update(min_repeats=9)),
            ("run_budget", lambda value: value["run_budgets"].update(failures=0)),
            ("campaign_budget", lambda value: value["campaign_budgets"].update(experiments=2)),
            ("ci", lambda value: value["execution"]["ci"].update(version="2")),
            ("permission", lambda value: value["execution"]["permissions"].append("admin")),
            ("candidate", lambda value: value["candidate"]["intervention"]["parameters"].update(condition_id="other")),
        )
        for name, mutate in mutations:
            with self.subTest(name=name):
                tampered = copy.deepcopy(frozen)
                mutate(tampered)
                with self.assertRaises(SchemaError) as caught:
                    compare_experiment(tampered, [], [])
                self.assertEqual(str(caught.exception), "FROZEN_MANIFEST_HASH_MISMATCH")

    def test_additional_uncontrolled_arm_differences_are_invalid(self):
        mutations = (
            ("dataset", lambda value: value["dataset"].update(version="synthetic-other")),
            ("verification", lambda value: value["verification"].update(runner_sha256="0" * 64)),
            ("permission", lambda value: value["execution"]["permissions"].append("admin")),
            ("role_floor", lambda value: value["agents"]["worker"].update(min_turns=1)),
            ("run_budget", lambda value: value["run_budgets"].update(total_tokens=1)),
            ("campaign_budget", lambda value: value["campaign_budgets"].update(experiments=2)),
            ("pricing", lambda value: value["token_accounting"]["prices"].update(cache_read_per_million="9")),
        )
        for name, mutate in mutations:
            with self.subTest(name=name):
                control = synthetic_manifest()
                candidate = copy.deepcopy(control)
                mutate(candidate)
                with self.assertRaises(SchemaError):
                    validate_controlled_compare(
                        control, candidate, control["candidate"]["intervention"],
                    )

    def test_manifest_hashes_are_independent_of_json_object_insertion_order(self):
        def reverse_objects(value):
            if isinstance(value, dict):
                return {key: reverse_objects(value[key]) for key in reversed(list(value))}
            if isinstance(value, list):
                return [reverse_objects(item) for item in value]
            return value

        source = synthetic_manifest()
        with tempfile.TemporaryDirectory() as directory:
            first = freeze_manifest(source, Path(directory) / "first.json")
            second = freeze_manifest(reverse_objects(source), Path(directory) / "second.json")
        self.assertEqual(first, second)

    def test_failed_freeze_never_opens_holdout_or_consumes_its_ledger(self):
        from optimize import cli

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = synthetic_manifest()
            del source["tools"]
            manifest_path = root / "synthetic-source.json"
            manifest_path.write_text(json.dumps(source), encoding="utf-8")
            holdout_path = root / "synthetic-holdout-canary.json"
            holdout_path.write_text(json.dumps(synthetic_run("synthetic-holdout")), encoding="utf-8")
            reads = []
            original = cli._read_object

            def tracked(path):
                reads.append(str(path))
                return original(path)

            with (
                mock.patch("optimize.experiments.RUNS_ROOT", root / "runs"),
                mock.patch("optimize.cli._read_object", side_effect=tracked),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                result = cli.main([
                    "--manifest", str(manifest_path),
                    "--holdout-run", str(holdout_path),
                ])
            self.assertEqual(result, 2)
            self.assertNotIn(str(holdout_path), reads)
            destination = root / "runs" / source["experiment_id"]
            self.assertFalse((destination / "holdout-ledger.json").exists())


class ComparisonAcceptanceTests(SyntheticExperiment):
    def test_run_start_commits_must_match_the_frozen_starting_commit(self):
        for run in self.runs:
            run["base_commit"] = "0" * 40
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertEqual(report["candidate"]["validation_status"], "UNVALIDATED")

    def test_quality_regression_precedes_inadequate_sample_inconclusive(self):
        for split in ("development", "holdout"):
            run = next(
                run for run in self.runs
                if run["run_id"] == "%s-candidate-task-1-1" % split
            )
            self.reject_run(run)
        self.manifest["thresholds"]["min_repeats"] = 3
        self.freeze()
        report = self.compare()
        self.assertEqual(report["gates"]["quality"]["status"], "FAIL")
        self.assertEqual(report["gates"]["sample_adequacy"]["status"], "UNKNOWN")
        self.assertEqual(report["verdict"], "REJECTED_QUALITY_REGRESSION")

    def test_acceptance_without_evidence_does_not_pass_quality(self):
        for run in self.runs:
            run["acceptance"]["evidence_ids"] = []
        report = self.compare()
        self.assertEqual(report["verdict"], "INCONCLUSIVE")
        self.assertEqual(report["gates"]["quality"]["status"], "UNKNOWN")
        self.assertIn("ACCEPTANCE_NOT_RECORDED", report["gates"]["quality"]["reasons"])

    def test_optional_ci_still_cannot_pass_when_ci_evidence_is_missing(self):
        self.manifest["execution"]["ci"]["required"] = False
        self.freeze()
        for run in self.runs:
            if run["arm"] == "candidate":
                del run["ci"]
        report = self.compare()
        self.assertEqual(report["verdict"], "INCONCLUSIVE")
        self.assertEqual(report["gates"]["ci"]["status"], "UNKNOWN")
        self.assertFalse(report["gates"]["ci"]["required"])

    def test_timed_out_candidate_runs_fail_reliability_without_being_dropped(self):
        for split in ("development", "holdout"):
            run = next(
                run for run in self.runs
                if run["run_id"] == "%s-candidate-task-1-1" % split
            )
            run["outcome"] = "timed_out"
            run["acceptance"] = {
                "outcome": "TIMED_OUT", "evidence_ids": ["synthetic-acceptance"],
            }
        report = self.compare()
        self.assertEqual(report["gates"]["reliability"]["status"], "FAIL")
        self.assertIn("development.timed_out", report["gates"]["reliability"]["regressions"])
        self.assertEqual(report["arms"]["holdout"]["candidate"]["timed_out_count"], 1)
        self.assertEqual(report["verdict"], "REJECTED_QUALITY_REGRESSION")

    def test_missing_timing_retry_intervention_and_acceptance_data_downgrade(self):
        for field in ("duration_ms", "retries", "human_interventions", "acceptance"):
            with self.subTest(field=field):
                if field != "duration_ms":
                    self.reset()
                for run in self.runs:
                    if run["arm"] == "candidate":
                        del run[field]
                report = self.compare()
                self.assertEqual(report["verdict"], "INCONCLUSIVE")
                self.assertEqual(report["gates"]["sample_adequacy"]["status"], "UNKNOWN")

    def test_efficiency_threshold_is_inclusive_but_lower_reduction_is_rejected(self):
        for split in ("development", "holdout"):
            self.replace_usage(
                split, "candidate", self.arm_usage(split, "candidate", candidate_tokens=1710),
            )
        report = self.compare()
        self.assertEqual(report["efficiency"]["holdout"]["reduction"], "0.1")
        self.assertEqual(report["gates"]["efficiency"]["status"], "PASS")
        self.assertEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")

        self.reset()
        for split in ("development", "holdout"):
            self.replace_usage(
                split, "candidate", self.arm_usage(split, "candidate", candidate_tokens=1711),
            )
        report = self.compare()
        self.assertEqual(report["gates"]["efficiency"]["status"], "FAIL")
        self.assertEqual(report["verdict"], "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN")

    def test_one_missing_repeat_is_inconclusive_even_when_tasks_remain_matched(self):
        removed = {"holdout-candidate-task-1-2", "holdout-control-task-1-2"}
        self.runs = [run for run in self.runs if run["run_id"] not in removed]
        self.usage = [record for record in self.usage if record["run_id"] not in removed]
        holdout = self.manifest["dataset"]["splits"]["holdout"]
        holdout["run_ids"] = [run_id for run_id in holdout["run_ids"] if run_id not in removed]
        for arm in ("baseline", "candidate"):
            declared = holdout["arms"][arm]["run_ids"]
            holdout["arms"][arm]["run_ids"] = [run_id for run_id in declared if run_id not in removed]
        self.freeze()
        report = self.compare()
        self.assertEqual(report["verdict"], "INCONCLUSIVE")
        sample = report["sample_size"]["holdout"]["candidate"]
        self.assertEqual(sample["repeats_per_task"]["holdout-task-1"], 1)
        self.assertIn("min_repeats", sample["inadequate"])

    def test_full_report_is_independent_of_input_order_for_repeated_shuffles(self):
        expected = self.compare()
        for seed in range(5):
            runs = copy.deepcopy(self.runs)
            usage = copy.deepcopy(self.usage)
            random.Random(seed).shuffle(runs)
            random.Random(seed + 50).shuffle(usage)
            with self.subTest(seed=seed):
                self.assertEqual(compare_experiment(self.frozen, runs, usage), expected)


class ArtifactAcceptanceTests(SyntheticExperiment):
    def test_sensitive_report_fields_and_secret_canaries_cannot_be_written(self):
        fields = (
            "raw_prompt", "source", "command", "cwd", "root", "output_tail",
            "repository_identity", "url", "urls", "secrets",
        )
        for key in fields:
            with self.subTest(key=key):
                report = self.compare()
                report[key] = "SYNTHETIC_SECRET_CANARY"
                rehash_report(report)
                with mock.patch("optimize.experiments.RUNS_ROOT", self.root / ("runs-" + key)):
                    with self.assertRaises(SchemaError) as caught:
                        write_artifacts(report, self.frozen["experiment_id"])
                self.assertEqual(str(caught.exception), "SENSITIVE_ARTIFACT_FIELD")

    def test_non_http_url_canaries_are_also_rejected_from_artifacts(self):
        for value in ("www.synthetic.invalid/secret", "data:synthetic-secret"):
            with self.subTest(value=value):
                report = self.compare()
                report["synthetic_note"] = value
                rehash_report(report)
                with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "url-runs"):
                    with self.assertRaises(SchemaError) as caught:
                        write_artifacts(report, self.frozen["experiment_id"])
                self.assertEqual(str(caught.exception), "SENSITIVE_ARTIFACT_URL")

    def test_staged_symlink_output_is_rejected_without_touching_target(self):
        report = self.compare()
        target = self.root / "synthetic-outside-target"
        target.write_text("do not overwrite", encoding="utf-8")
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            _frozen, destination = stage_manifest(
                copy.deepcopy(self.manifest), self.frozen["experiment_id"],
            )
            (destination / "evidence.json").symlink_to(target)
            with self.assertRaises(SchemaError):
                write_staged_artifacts(report, destination)
        self.assertEqual(target.read_text(encoding="utf-8"), "do not overwrite")


class SyntheticAdapterFixtureTests(unittest.TestCase):
    def test_fixture_is_visibly_synthetic_and_all_sensitive_canaries_are_omitted(self):
        path = Path(__file__).parent / "fixtures" / "synthetic_verification_final_v1.json"
        raw = path.read_text(encoding="utf-8")
        self.assertIn("synthetic", raw)
        record = load_json_object(raw)
        self.assertEqual(record["version"], 1)
        self.assertEqual(record["record_type"], "final")
        fragment = verification_to_fragment(record)
        encoded = json.dumps(fragment, sort_keys=True)
        for canary in ("root-canary", "repository-canary", "ci.invalid", "https://"):
            self.assertNotIn(canary, encoded)
        for field in ("command", "cwd", "root", "output_tail", "repository", "url"):
            self.assertNotIn(field, fragment)
        self.assertEqual(fragment["outcome"], "UNKNOWN")
        self.assertEqual(fragment["acceptance_correlation"], "NOT_ESTABLISHED")
        self.assertNotIn("task_acceptance", fragment)
        self.assertEqual(
            fragment["omitted_fields"],
            ["command", "cwd", "root", "output_tail", "repository_identity", "urls"],
        )

    def test_non_http_url_forms_cannot_leak_through_identity_fields(self):
        from optimize.tests.test_adapters import synthetic_check

        for field, value in (
            ("head", "www.synthetic.invalid/canary"),
            ("tree_hash", "data:synthetic-canary"),
        ):
            with self.subTest(field=field):
                record = synthetic_check()
                record[field] = value
                with self.assertRaises(SchemaError):
                    verification_to_fragment(record)


if __name__ == "__main__":
    unittest.main()
