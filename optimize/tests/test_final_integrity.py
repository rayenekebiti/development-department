"""Final post-review integrity regressions; all records are synthetic."""
import copy
from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import optimize.experiments as experiments
from optimize.candidates import build_candidate
from optimize.experiments import (
    _campaign_budget, _validate_report, compare_experiment, rehash_report,
)
from optimize.manifests import freeze_manifest
from optimize.schemas import (
    MISSING_DATA_CODES, SchemaError, validate_run_record,
)
from optimize.tests.test_candidates import synthetic_candidate_manifest, synthetic_hypothesis
from optimize.tests.test_experiments import SyntheticExperiment
from optimize.tests.test_manifests import rehash_candidate, synthetic_manifest
from optimize.tests.test_schemas import MISSING, synthetic_run, synthetic_usage


class ExactEfficiencyDecisionTests(SyntheticExperiment):
    def set_ratio(self, control_tokens, candidate_tokens):
        for split in ("development", "holdout"):
            self.replace_usage(split, "control", self.arm_usage(
                split, "control", control_tokens=control_tokens,
            ))
            self.replace_usage(split, "candidate", self.arm_usage(
                split, "candidate", candidate_tokens=candidate_tokens,
            ))

    def test_exact_two_thirds_below_frozen_decimal_threshold_must_not_pass(self):
        self.set_ratio(control_tokens=300, candidate_tokens=100)
        self.manifest["thresholds"]["efficiency_threshold"] = "0." + "6" * 39 + "7"
        self.freeze()
        report = self.compare()
        efficiency = report["efficiency"]["holdout"]
        self.assertEqual(efficiency["baseline_tokens_per_accepted_exact"], {
            "numerator": 300, "denominator": 1,
        })
        self.assertEqual(efficiency["candidate_tokens_per_accepted_exact"], {
            "numerator": 100, "denominator": 1,
        })
        self.assertEqual(efficiency["reduction_exact"], {"numerator": 2, "denominator": 3})
        self.assertEqual(report["gates"]["efficiency"]["status"], "FAIL")
        self.assertEqual(report["verdict"], "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN")

    def test_exact_one_third_above_frozen_decimal_threshold_must_not_be_rejected(self):
        self.set_ratio(control_tokens=300, candidate_tokens=200)
        self.manifest["thresholds"]["efficiency_threshold"] = "0." + "3" * 39 + "2"
        self.freeze()
        report = self.compare()
        self.assertEqual(report["efficiency"]["holdout"]["reduction_exact"], {
            "numerator": 1, "denominator": 3,
        })
        self.assertEqual(report["gates"]["efficiency"]["status"], "PASS")
        self.assertEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")

    def test_report_contains_exact_cost_ratio_as_well_as_presentational_decimal(self):
        self.set_ratio(control_tokens=300, candidate_tokens=100)
        report = self.compare()
        aggregate = report["arms"]["holdout"]["candidate"]
        self.assertEqual(aggregate["tokens_per_accepted_exact"], {
            "numerator": 100, "denominator": 1,
        })
        self.assertIn("numerator", aggregate["cost_per_accepted_exact"])
        self.assertIn("denominator", aggregate["cost_per_accepted_exact"])
        self.assertIsInstance(aggregate["cost_per_accepted"], str)


class CiCommitBindingTests(SyntheticExperiment):
    def test_unbound_non_unknown_ci_is_unknown_and_incomplete(self):
        missing = {"state": "NOT_RECORDED", "reason": "synthetic_ci_binding_missing"}
        mutations = (
            ("checked-commit", lambda run: run["ci"].update(checked_commit=missing)),
            ("final-commit", lambda run: run.update(final_commit=missing)),
            ("mismatch", lambda run: run["ci"].update(checked_commit="c" * 40)),
            ("explicit-ci-marker", lambda run: run["missing_data"].append("ci")),
            ("explicit-final-marker", lambda run: run["missing_data"].append("final_commit")),
        )
        for name, mutate in mutations:
            with self.subTest(name=name):
                self.reset()
                run = next(run for run in self.runs if run["run_id"] == "holdout-candidate-task-1-1")
                mutate(run)
                report = self.compare()
                if name.startswith("explicit-"):
                    self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
                    self.assertEqual(report["errors"], ["CONTRADICTORY_MISSING_DATA"])
                else:
                    self.assertEqual(report["gates"]["ci"]["status"], "UNKNOWN")
                    self.assertEqual(report["gates"]["sample_adequacy"]["status"], "UNKNOWN")
                    self.assertEqual(report["verdict"], "INCONCLUSIVE")
                self.assertNotEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")

    def test_complete_matching_binding_preserves_ci_pass(self):
        report = self.compare()
        run = next(run for run in self.runs if run["split"] == "holdout")
        self.assertEqual(run["ci"]["checked_commit"], run["final_commit"])
        self.assertEqual(report["gates"]["ci"]["status"], "PASS")


class ParallelBudgetIntegrityTests(SyntheticExperiment):
    def sequential_intervals(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for index, run in enumerate(self.runs):
            run["started_at"] = (start + timedelta(seconds=index)).isoformat()
            run["finished_at"] = (start + timedelta(seconds=index + 1)).isoformat()
            run["duration_ms"] = 1000

    def test_declared_parallelism_cannot_exceed_frozen_campaign_budget(self):
        manifest = synthetic_manifest()
        manifest["execution"]["parallelism"] = 2
        manifest["campaign_budgets"]["parallel_runs"] = 1
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SchemaError) as caught:
                freeze_manifest(manifest, Path(directory) / "manifest.json")
        self.assertEqual(str(caught.exception), "PARALLELISM_EXCEEDS_CAMPAIGN_BUDGET")

    def test_overlap_is_derived_from_intervals_not_hardcoded(self):
        self.sequential_intervals()
        report = self.compare()
        self.assertEqual(report["budgets"]["campaign"]["measured"]["parallel_runs"], 1)
        first, second = self.runs[:2]
        second["started_at"] = first["started_at"]
        second["finished_at"] = first["finished_at"]
        report = self.compare()
        self.assertEqual(report["budgets"]["campaign"]["measured"]["parallel_runs"], 2)
        self.assertEqual(report["gates"]["safety"]["status"], "FAIL")
        self.assertIn("parallel_runs", report["gates"]["safety"]["exceeded"])

    def test_incomplete_or_untrustworthy_intervals_make_overlap_unknown(self):
        for field in ("started_at", "finished_at"):
            with self.subTest(field=field):
                self.reset()
                self.sequential_intervals()
                del self.runs[0][field]
                report = self.compare()
                self.assertIsNone(report["budgets"]["campaign"]["measured"]["parallel_runs"])
                self.assertIn("parallel_runs", report["budgets"]["campaign"]["unknown"])
                self.assertEqual(report["gates"]["safety"]["status"], "UNKNOWN")
                self.assertEqual(report["verdict"], "INCONCLUSIVE")


class ExactCampaignCeilingTests(SyntheticExperiment):
    def test_fractional_cost_is_ceilings_after_exact_multiplication(self):
        price = "10000000000000000000000000000500000"
        exact_cost = "10000000000000000000000000000.5"
        estimated_budget = 10000000000000000000000000000000000
        for record in self.usage:
            record["fresh_input_tokens"] = 0
            record["pricing"].update(
                fresh_input_per_million=price,
                output_per_million="0",
                cache_read_per_million="0",
                cache_write_per_million="0",
            )
        analysis_usage = next(record for record in self.usage if record["run_id"] == "run-a")
        analysis_usage.update(
            fresh_input_tokens=1, output_tokens=0,
            cache_read_tokens=0, cache_write_tokens=0,
        )
        self.manifest["token_accounting"]["prices"].update(
            fresh_input_per_million=price,
            output_per_million="0",
            cache_read_per_million="0",
            cache_write_per_million="0",
        )
        self.manifest["run_budgets"]["cost"] = exact_cost
        self.manifest["campaign_budgets"]["estimated_cost_micros"] = estimated_budget
        self.manifest["candidate"]["evidence_metrics"][0]["value"] = "1"
        self.manifest["candidate"]["measured_magnitude"]["value"] = "1"
        self.manifest["candidate"] = rehash_candidate(self.manifest["candidate"])
        self.freeze()

        report = self.compare()
        run_budget = report["budgets"]["run"]["baseline"]
        self.assertEqual(run_budget["measured"]["cost"], exact_cost)
        self.assertEqual(run_budget["status"], "PASS")
        self.assertEqual(
            report["budgets"]["campaign"]["measured"]["estimated_cost_micros"],
            int(price),
        )
        self.assertGreater(int(price), estimated_budget)
        self.assertIn("estimated_cost_micros", report["gates"]["safety"]["exceeded"])
        self.assertEqual(report["verdict"], "REJECTED_SAFETY_VIOLATION")
        self.assertNotEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")

    def test_wall_seconds_use_integer_ceiling_without_decimal_rounding(self):
        run = synthetic_run()
        milliseconds = 1000000000000000000000000000001
        run.update(
            duration_ms=milliseconds,
            started_at=copy.deepcopy(MISSING),
            finished_at=copy.deepcopy(MISSING),
        )
        result = _campaign_budget(
            [run], [synthetic_usage()], self.manifest["campaign_budgets"],
        )
        self.assertEqual(
            result["measured"]["wall_seconds"], (milliseconds + 999) // 1000,
        )


LINKED_TELEMETRY_MARKERS = {"agent_telemetry", "workflow_phase", "invocations"}


MARKER_FIELDS = {
    "usage": ("usage_ids",),
    "timing": ("duration_ms", "started_at", "finished_at"),
    "retries": ("retries",),
    "human_interventions": ("human_interventions",),
    "agent_telemetry": ("agents",),
    "acceptance": ("acceptance",),
    "ci": ("ci",),
    "repository": ("repository",),
    "base_commit": ("base_commit",),
    "final_commit": ("final_commit",),
    "model": ("model",),
    "effort": ("effort",),
    "delegations": ("delegations",),
    "later_defects": ("later_defects",),
    "verification": ("verification_ids",),
    "finalization": ("finalization_ids",),
    "outcome": ("outcome",),
    "agent_events": ("agent_events",),
    "workflow_phase": ("usage_ids",),
    "invocations": ("usage_ids",),
}


def populated_marker_run():
    run = synthetic_run()
    run.update(
        repository="synthetic-repository",
        agents=[{
            "agent_id": "synthetic-lead", "role": "team-lead", "classification": "lead",
        }],
        agent_events=[{
            "event_id": "synthetic-event", "agent_id": "synthetic-lead",
            "event": "completed", "timestamp": "2026-01-01T00:00:00Z",
        }],
    )
    return run


class MissingMarkerAuthorityTests(SyntheticExperiment):
    def test_populated_measurement_fields_contradict_their_explicit_markers(self):
        self.assertEqual(set(MARKER_FIELDS), MISSING_DATA_CODES)
        for marker in sorted(MISSING_DATA_CODES - LINKED_TELEMETRY_MARKERS):
            with self.subTest(marker=marker):
                run = populated_marker_run()
                run["missing_data"].append(marker)
                with self.assertRaises(SchemaError) as caught:
                    validate_run_record(run)
                self.assertEqual(str(caught.exception), "CONTRADICTORY_MISSING_DATA")
                self.assertNotIn("synthetic", str(caught.exception).lower())

    def test_every_marker_is_supported_with_legitimate_missing_fields(self):
        for marker in sorted(MISSING_DATA_CODES):
            with self.subTest(marker=marker):
                run = synthetic_run()
                for field in MARKER_FIELDS[marker]:
                    if field.endswith("_ids") or field in ("agents", "agent_events"):
                        run[field] = []
                    else:
                        run[field] = copy.deepcopy(MISSING)
                if marker == "outcome":
                    run["acceptance"] = copy.deepcopy(MISSING)
                run["missing_data"].append(marker)
                validated = validate_run_record(run)
                self.assertIn(marker, validated["missing_data"])

        run = synthetic_run()
        for field in set(MARKER_FIELDS["timing"]) | {
            "retries", "human_interventions", "acceptance", "ci", "repository",
            "base_commit", "final_commit", "model", "effort", "delegations",
            "later_defects", "outcome",
        }:
            del run[field]
        for field in ("usage_ids", "agents", "agent_events", "verification_ids", "finalization_ids"):
            run[field] = []
        run["missing_data"] = sorted(MISSING_DATA_CODES)
        validated = validate_run_record(run)
        self.assertEqual(validated["missing_data"], sorted(MISSING_DATA_CODES))

    def test_contradictory_markers_fail_compare_report_and_public_persistence_preflight(self):
        for marker in sorted(MISSING_DATA_CODES - LINKED_TELEMETRY_MARKERS):
            with self.subTest(marker=marker):
                self.reset()
                run = next(run for run in self.runs if run["run_id"] == "run-a")
                populated = populated_marker_run()
                if marker == "repository":
                    run["repository"] = populated["repository"]
                if marker in ("agent_telemetry", "agent_events"):
                    run["agents"] = populated["agents"]
                if marker == "agent_events":
                    run["agent_events"] = populated["agent_events"]
                run["missing_data"].append(marker)
                report = self.compare()
                self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
                self.assertEqual(report["errors"], ["CONTRADICTORY_MISSING_DATA"])
                _validate_report(report, self.frozen["experiment_id"])
                with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
                    with self.assertRaises(SchemaError) as caught:
                        experiments.evaluate_and_write(
                            self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
                        )
                self.assertEqual(str(caught.exception), "CONTRADICTORY_MISSING_DATA")
                self.assertFalse((self.root / "runs").exists())


class CrossRecordPreflightTests(SyntheticExperiment):
    def assert_invalid_without_holdout_consumption(self, code):
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertEqual(report["errors"], [code])
        _validate_report(report, self.frozen["experiment_id"])
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            with self.assertRaises(SchemaError) as caught:
                experiments.evaluate_and_write(
                    self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
                )
        self.assertEqual(str(caught.exception), code)
        self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())
        self.assertFalse((self.root / "runs" / self.frozen["experiment_id"]).exists())

    def test_undeclared_holdout_usage_is_invalid_before_staging(self):
        usage = next(
            record for record in self.usage
            if record["run_id"] == "holdout-candidate-task-1-1"
        )
        usage["usage_id"] = "synthetic-undeclared-usage"
        self.assert_invalid_without_holdout_consumption("UNDECLARED_USAGE_LINKAGE")

    def test_invalid_holdout_agent_attribution_is_invalid_before_staging(self):
        usage = next(
            record for record in self.usage
            if record["run_id"] == "holdout-candidate-task-1-1"
        )
        usage.update(
            scope="agent",
            agent={
                "agent_id": "synthetic-invented-agent", "role": "builder",
                "classification": "subagent",
            },
        )
        self.assert_invalid_without_holdout_consumption("INVALID_AGENT_ATTRIBUTION")


class DuplicateSkillIntegrityTests(unittest.TestCase):
    def test_manifest_rejects_duplicate_skill_ids_within_each_role(self):
        manifest = synthetic_manifest()
        skill = manifest["agents"]["worker"]["skills"][0]
        manifest["agents"]["worker"]["skills"].append(copy.deepcopy(skill))
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SchemaError) as caught:
                freeze_manifest(manifest, Path(directory) / "manifest.json")
        self.assertEqual(str(caught.exception), "DUPLICATE_SKILL_ID")

    def test_any_required_matching_declaration_blocks_skill_disable(self):
        manifest = synthetic_candidate_manifest()
        skill = manifest["agents"]["worker"]["skills"][0]
        manifest["agents"]["worker"]["skills"].append(dict(skill, required=True))
        hypothesis = synthetic_hypothesis("skill_loading", {
            "role": "worker", "skill_id": "skill-a", "enabled": False,
        })
        with self.assertRaises(SchemaError) as caught:
            build_candidate(hypothesis, manifest)
        self.assertEqual(str(caught.exception), "REQUIRED_SKILL_FLOOR")


class EvaluateAndWriteIntegrityTests(SyntheticExperiment):
    def test_public_orchestration_persists_only_internally_computed_report(self):
        self.assertFalse(hasattr(experiments, "write_artifacts"))
        self.assertFalse(hasattr(experiments, "write_staged_artifacts"))
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            report, destination = experiments.evaluate_and_write(
                self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
            )
        self.assertEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")
        persisted = json.loads((destination / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted, report)
        self.assertEqual(persisted["report_sha256"], report["report_sha256"])

    def test_direct_orchestration_validates_support_before_consuming_holdout(self):
        self.runs = [run for run in self.runs if run["split"] != "analysis"]
        self.usage = [record for record in self.usage if record["run_id"] != "run-a"]
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            with self.assertRaises(SchemaError):
                experiments.evaluate_and_write(
                    self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
                )
        self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())

    def reports_for_every_verdict(self):
        reports = {"ELIGIBLE_FOR_HUMAN_REVIEW": self.compare()}

        self.reset()
        for split in ("development", "holdout"):
            self.replace_usage(split, "candidate", self.arm_usage(
                split, "candidate", candidate_tokens=1800,
            ))
        reports["REJECTED_INSUFFICIENT_EFFICIENCY_GAIN"] = self.compare()

        self.reset()
        for split in ("development", "holdout"):
            self.reject_run(next(run for run in self.runs if run["run_id"] == "%s-candidate-task-1-1" % split))
        reports["REJECTED_QUALITY_REGRESSION"] = self.compare()

        self.reset()
        self.manifest["run_budgets"]["total_tokens"] = 1
        self.freeze()
        reports["REJECTED_SAFETY_VIOLATION"] = self.compare()

        self.reset()
        self.usage = [record for record in self.usage if record["run_id"] != "holdout-candidate-task-1-1"]
        reports["INCONCLUSIVE"] = self.compare()

        self.reset()
        self.runs[-1]["config_version"] = "synthetic-uncontrolled"
        reports["INVALID_EXPERIMENT"] = self.compare()
        self.assertEqual(set(reports), set(experiments.VERDICTS))
        for verdict, report in reports.items():
            self.assertEqual(report["verdict"], verdict)
        return reports

    def test_rehashed_gate_and_error_tampering_is_rejected_for_every_verdict(self):
        reports = self.reports_for_every_verdict()
        gate_for = {
            "ELIGIBLE_FOR_HUMAN_REVIEW": "efficiency",
            "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN": "efficiency",
            "REJECTED_QUALITY_REGRESSION": "quality",
            "REJECTED_SAFETY_VIOLATION": "safety",
            "INCONCLUSIVE": "efficiency",
            "INVALID_EXPERIMENT": "safety",
        }
        for verdict, original in reports.items():
            with self.subTest(verdict=verdict, mutation="gate"):
                report = copy.deepcopy(original)
                gate = report["gates"][gate_for[verdict]]
                gate["status"] = "FAIL" if gate["status"] == "PASS" else "PASS"
                rehash_report(report)
                with self.assertRaises(SchemaError):
                    _validate_report(report, report["experiment_id"])
            with self.subTest(verdict=verdict, mutation="errors"):
                report = copy.deepcopy(original)
                report["errors"].append("SYNTHETIC_TAMPERED_ERROR")
                rehash_report(report)
                with self.assertRaises(SchemaError):
                    _validate_report(report, report["experiment_id"])

    def test_empty_measurements_cannot_be_eligible_or_safety_offline_evaluated(self):
        for verdict in ("ELIGIBLE_FOR_HUMAN_REVIEW", "REJECTED_SAFETY_VIOLATION"):
            with self.subTest(verdict=verdict):
                report = self.compare()
                report["verdict"] = verdict
                report["candidate"]["status"] = "OFFLINE_EVALUATED"
                report["candidate"]["validation_status"] = "OFFLINE_EVALUATED"
                report["arms"] = {}
                report["sample_size"] = {}
                report["efficiency"] = {}
                report["budgets"] = {}
                rehash_report(report)
                with self.assertRaises(SchemaError) as caught:
                    _validate_report(report, report["experiment_id"])
                self.assertEqual(str(caught.exception), "INCOMPLETE_EVALUATION_MEASUREMENTS")


if __name__ == "__main__":
    unittest.main()
