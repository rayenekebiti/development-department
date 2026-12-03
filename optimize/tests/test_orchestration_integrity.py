"""Post-review orchestration integrity regressions with explicit synthetic data."""
import contextlib
import copy
import io
import json
import unittest
from unittest import mock

from optimize.experiments import (
    LIMITATIONS, _validate_report, evaluate_and_write, rehash_report, stage_manifest,
)
from optimize.schemas import SchemaError, validate_run_record
from optimize.tests.test_candidates import synthetic_hypothesis
from optimize.tests.test_experiments import SyntheticExperiment
from optimize.tests.test_manifests import rehash_candidate


class DeclaredRunIntegrityTests(SyntheticExperiment):
    def test_every_declared_development_and_holdout_run_is_mandatory(self):
        for split, arm in (("development", "candidate"), ("holdout", "control")):
            with self.subTest(split=split, arm=arm):
                self.reset()
                run_id = "%s-%s-task-1-2" % (split, arm)
                self.runs = [run for run in self.runs if run["run_id"] != run_id]
                self.usage = [record for record in self.usage if record["run_id"] != run_id]
                report = self.compare()
                self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
                self.assertIn("DECLARED_RUN_SET_MISMATCH", report["errors"])
                self.assertEqual(report["candidate"]["validation_status"], "UNVALIDATED")

    def test_repeat_multiplicities_must_match_across_arms(self):
        run = next(run for run in self.runs if run["run_id"] == "holdout-candidate-task-1-2")
        run["task_id"] = "holdout-task-2"
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("REPEAT_MULTIPLICITY_MISMATCH", report["errors"])

    def test_run_configuration_hash_is_required_and_bound_to_its_arm(self):
        self.assertNotEqual(
            self.frozen["baseline_configuration_sha256"],
            self.frozen["candidate_configuration_sha256"],
        )
        run = next(run for run in self.runs if run["run_id"] == "development-candidate-task-1-1")
        self.assertEqual(
            run["configuration_sha256"], self.frozen["candidate_configuration_sha256"],
        )
        run["configuration_sha256"] = self.frozen["baseline_configuration_sha256"]
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("UNCONTROLLED_CONFIGURATION_HASH", report["errors"])

    def test_configuration_hash_is_a_required_canonical_run_field(self):
        run = next(run for run in self.runs if run["split"] == "analysis")
        del run["configuration_sha256"]
        with self.assertRaises(SchemaError) as caught:
            validate_run_record(run)
        self.assertEqual(str(caught.exception), "MISSING_FIELD")

    def test_model_effort_and_agent_identities_are_frozen(self):
        mutations = (
            ("model", "uncontrolled-model"),
            ("effort", "minimal"),
        )
        for field, value in mutations:
            with self.subTest(field=field):
                self.reset()
                next(run for run in self.runs if run["arm"] == "candidate")[field] = value
                report = self.compare()
                self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
                self.assertIn("UNCONTROLLED_RUN_IDENTITY", report["errors"])

        self.reset()
        next(run for run in self.runs if run["arm"] == "candidate")["agents"] = [{
            "agent_id": "synthetic-uncontrolled-agent",
            "role": "uncontrolled-role",
            "classification": "subagent",
        }]
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("UNCONTROLLED_RUN_IDENTITY", report["errors"])


class FrozenTaskClassificationTests(SyntheticExperiment):
    def test_task_class_is_frozen_by_task_id(self):
        self.assertEqual(
            self.frozen["dataset"]["task_classes"]["holdout-task-1"], "synthetic-class",
        )
        next(run for run in self.runs if run["run_id"] == "holdout-candidate-task-1-1")[
            "task_class"
        ] = "lower-risk-synthetic"
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("UNCONTROLLED_TASK_CLASS", report["errors"])

    def test_lower_risk_string_cannot_bypass_critical_zero_regression(self):
        self.manifest["thresholds"].update(
            quality_threshold="0.50", completeness_threshold="0.50",
            reliability_threshold="0.50",
        )
        for run in self.runs:
            run["task_class"] = "lower-risk-auth-payments"
        self.freeze()
        for split in ("development", "holdout"):
            self.reject_run(next(
                run for run in self.runs
                if run["run_id"] == "%s-candidate-task-1-1" % split
            ))
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("UNCONTROLLED_TASK_CLASS", report["errors"])

    def test_only_predeclared_lower_risk_task_ids_receive_frozen_margin(self):
        self.manifest["thresholds"].update(
            quality_threshold="0.50", completeness_threshold="0.50",
            reliability_threshold="0.50",
        )
        evaluated_tasks = [
            task for split in ("development", "holdout")
            for task in self.manifest["dataset"]["splits"][split]["task_ids"]
        ]
        self.manifest["dataset"]["lower_risk_task_ids"] = evaluated_tasks
        for task in evaluated_tasks:
            self.manifest["dataset"]["task_classes"][task] = "lower-risk-synthetic"
        for run in self.runs:
            if run["task_id"] in evaluated_tasks:
                run["task_class"] = "lower-risk-synthetic"
        self.freeze()
        for split in ("development", "holdout"):
            self.reject_run(next(
                run for run in self.runs
                if run["run_id"] == "%s-candidate-task-1-1" % split
            ))
        report = self.compare()
        self.assertEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")
        self.assertFalse(report["gates"]["quality"]["critical_zero_regression"])
        self.assertEqual(
            report["non_inferiority"]["lower_risk_task_ids"], sorted(evaluated_tasks),
        )


class ActualCandidateSupportTests(SyntheticExperiment):
    def test_removing_all_support_records_never_becomes_eligible(self):
        self.runs = [run for run in self.runs if run["split"] != "analysis"]
        self.usage = [
            record for record in self.usage
            if record["run_id"] != "run-a"
        ]
        report = self.compare()
        self.assertIn(report["verdict"], ("INVALID_EXPERIMENT", "INCONCLUSIVE"))
        self.assertNotEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")
        self.assertEqual(report["candidate"]["validation_status"], "UNVALIDATED")

    def test_removing_support_usage_never_becomes_eligible(self):
        self.usage = [record for record in self.usage if record["run_id"] != "run-a"]
        report = self.compare()
        self.assertIn(report["verdict"], ("INVALID_EXPERIMENT", "INCONCLUSIVE"))
        self.assertNotEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")

    def test_evidence_refs_must_exist_in_sanitized_support_records(self):
        self.manifest["candidate"]["evidence_refs"] = ["synthetic-forged-evidence"]
        self.manifest["candidate"] = rehash_candidate(self.manifest["candidate"])
        self.freeze()
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("CANDIDATE_EVIDENCE_REFERENCE_MISSING", report["errors"])

    def test_deterministic_support_metric_is_recomputed(self):
        self.manifest["candidate"]["evidence_metrics"][0]["value"] = "1"
        self.manifest["candidate"] = rehash_candidate(self.manifest["candidate"])
        self.freeze()
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("CANDIDATE_EVIDENCE_METRIC_MISMATCH", report["errors"])

    def test_measured_magnitude_is_also_recomputed(self):
        self.manifest["candidate"]["measured_magnitude"]["value"] = "1"
        self.manifest["candidate"] = rehash_candidate(self.manifest["candidate"])
        self.freeze()
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("CANDIDATE_MEASURED_MAGNITUDE_MISMATCH", report["errors"])

    def test_genuine_supplied_support_is_valid(self):
        report = self.compare()
        self.assertEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")
        support = next(run for run in self.runs if run["run_id"] == "run-a")
        self.assertIn("synthetic-evidence-ref", support["verification_ids"])
        self.assertEqual(
            self.manifest["candidate"]["evidence_metrics"],
            [{"metric": "total_tokens", "value": "1900", "label": "DERIVED"}],
        )


class GlobalHoldoutLedgerTests(SyntheticExperiment):
    def test_same_dataset_holdout_cannot_be_reused_across_experiments(self):
        second = copy.deepcopy(self.manifest)
        second["experiment_id"] = "synthetic-experiment-two"
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            stage_manifest(
                copy.deepcopy(self.manifest), self.manifest["experiment_id"], *self.support_records(),
            )
            with self.assertRaises(SchemaError) as caught:
                stage_manifest(second, second["experiment_id"], *self.support_records())
        self.assertEqual(str(caught.exception), "HOLDOUT_ALREADY_CONSUMED")

    def test_changed_candidate_cannot_reuse_the_same_global_holdout(self):
        second = copy.deepcopy(self.manifest)
        second["experiment_id"] = "synthetic-experiment-two"
        second["candidate"]["quality_risks"].append("RELIABILITY_REGRESSION")
        second["candidate"] = rehash_candidate(second["candidate"])
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            stage_manifest(
                copy.deepcopy(self.manifest), self.manifest["experiment_id"], *self.support_records(),
            )
            with self.assertRaises(SchemaError) as caught:
                stage_manifest(second, second["experiment_id"], *self.support_records())
        self.assertEqual(str(caught.exception), "HOLDOUT_ALREADY_CONSUMED")

    def test_global_ledger_is_dataset_split_and_exact_holdout_bound(self):
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            _frozen, destination = stage_manifest(
                copy.deepcopy(self.manifest), self.manifest["experiment_id"], *self.support_records(),
            )
            ledgers = list((self.root / "runs" / "holdout-ledgers").glob("*.json"))
            self.assertEqual(len(ledgers), 1)
            self.assertEqual(ledgers[0].name, self.frozen["dataset"]["holdout_bound_key"] + ".json")
            copied = json.loads((destination / "holdout-ledger.json").read_text(encoding="utf-8"))
            shared = json.loads(ledgers[0].read_text(encoding="utf-8"))
            self.assertEqual(copied, shared)

    def test_failed_candidate_validation_does_not_consume_global_holdout(self):
        invalid = copy.deepcopy(self.manifest)
        invalid["candidate"]["evidence_metrics"][0]["value"] = "not-a-decimal"
        invalid["candidate"] = rehash_candidate(invalid["candidate"])
        valid = copy.deepcopy(self.manifest)
        valid["experiment_id"] = "synthetic-experiment-two"
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            with self.assertRaises(SchemaError):
                stage_manifest(invalid, invalid["experiment_id"], *self.support_records())
            stage_manifest(valid, valid["experiment_id"], *self.support_records())

    def test_cli_support_failure_neither_consumes_nor_opens_holdout(self):
        from optimize import cli

        self.runs = [run for run in self.runs if run["split"] != "analysis"]
        self.usage = [record for record in self.usage if record["run_id"] != "run-a"]

        def write(name, value):
            path = self.root / name
            path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
            return str(path)

        args = [
            "--manifest", write("source-manifest.json", self.manifest),
            "--hypothesis", write("hypothesis.json", synthetic_hypothesis()),
        ]
        by_run = {run["run_id"]: run for run in self.runs}
        for split in ("development", "holdout"):
            for run in self.runs:
                if run["split"] == split:
                    args.extend(["--%s-run" % split, write(run["run_id"] + ".json", run)])
            for record in self.usage:
                if by_run[record["run_id"]]["split"] == split:
                    args.extend(["--%s-usage" % split, write(record["usage_id"] + ".json", record)])

        reads = []
        original = cli._read_object

        def tracked(path):
            reads.append(str(path))
            return original(path)

        with (
            mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"),
            mock.patch("optimize.cli._read_object", side_effect=tracked),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = cli.main(args)
        self.assertEqual(result, 2)
        self.assertFalse(any("holdout" in path for path in reads))
        self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())


class ArtifactBoundaryInvariantTests(SyntheticExperiment):
    def test_rehashing_cannot_forge_execution_promotion_or_evidence_boundaries(self):
        mutations = (
            ("installed-true", lambda report: report.update(installed=True)),
            ("installed-zero", lambda report: report.update(installed=0)),
            ("promotion", lambda report: report.update(promotion="APPROVED")),
            ("execution", lambda report: report.update(real_campaign_execution="EXECUTED")),
            ("warnings", lambda report: report.update(warnings=[])),
            ("holdout", lambda report: report.update(holdout={"consumption": "NOT_REQUIRED", "reuse": "ALLOWED"})),
            ("limitations", lambda report: report.update(limitations=[])),
        )
        for name, mutate in mutations:
            with self.subTest(name=name):
                self.reset()
                report = self.compare()
                mutate(report)
                rehash_report(report)
                with self.assertRaises(SchemaError):
                    _validate_report(report, self.frozen["experiment_id"])

    def test_exact_fixed_artifact_values_survive_rehash(self):
        report = self.compare()
        self.assertIs(report["installed"], False)
        self.assertEqual(report["promotion"], "HUMAN_REVIEW_REQUIRED")
        self.assertEqual(report["real_campaign_execution"], "NOT_IMPLEMENTED")
        self.assertEqual(report["limitations"], list(LIMITATIONS))
        self.assertEqual(report["holdout"]["reuse"], "GLOBALLY_FORBIDDEN")
        self.assertEqual(
            report["manifest"]["execution"]["sandbox"], "offline-only",
        )
        self.assertIs(report["manifest"]["execution"]["network"], False)
        rehash_report(report)
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            report, destination = evaluate_and_write(
                self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
            )
        self.assertTrue((destination / "report.json").is_file())


if __name__ == "__main__":
    unittest.main()
