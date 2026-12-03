import copy
import contextlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from optimize.candidates import INTERVENTION_CLASSES, build_candidate
from optimize.experiments import (
    VERDICTS,
    _validate_report,
    _write_staged_artifacts,
    compare_experiment,
    evaluate_and_write,
    rehash_report,
    stage_manifest,
)
from optimize.manifests import canonical_json, consume_holdout, freeze_manifest
from optimize.schemas import (
    BUDGET_DIMENSIONS,
    CAMPAIGN_BUDGET_DIMENSIONS,
    SchemaError,
)
from optimize.tests.test_candidates import synthetic_hypothesis
from optimize.tests.test_manifests import synthetic_manifest
from optimize.tests.test_schemas import synthetic_run, synthetic_usage


class SyntheticExperiment(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.manifest_path = self.root / "frozen-manifest.json"
        self.manifest = synthetic_manifest()
        self.manifest["conditions"] = {
            "condition-a": {"enabled": True, "protected": False, "category": "general"}
        }
        self.manifest["dataset"]["splits"] = {
            "analysis": {
                "run_ids": ["run-a"], "task_ids": ["task-a"],
                "arms": {"baseline": {"run_ids": ["run-a"]}, "candidate": {"run_ids": []}},
            },
            "development": {
                "run_ids": [
                    "%s-%s-task-%d-%d" % ("development", arm, task, repeat)
                    for arm in ("control", "candidate")
                    for task in (1, 2) for repeat in (1, 2)
                ],
                "task_ids": ["development-task-1", "development-task-2"],
                "arms": {
                    "baseline": {"run_ids": [
                        "development-control-task-%d-%d" % (task, repeat)
                        for task in (1, 2) for repeat in (1, 2)
                    ]},
                    "candidate": {"run_ids": [
                        "development-candidate-task-%d-%d" % (task, repeat)
                        for task in (1, 2) for repeat in (1, 2)
                    ]},
                },
            },
            "holdout": {
                "run_ids": [
                    "%s-%s-task-%d-%d" % ("holdout", arm, task, repeat)
                    for arm in ("control", "candidate")
                    for task in (1, 2) for repeat in (1, 2)
                ],
                "task_ids": ["holdout-task-1", "holdout-task-2"],
                "arms": {
                    "baseline": {"run_ids": [
                        "holdout-control-task-%d-%d" % (task, repeat)
                        for task in (1, 2) for repeat in (1, 2)
                    ]},
                    "candidate": {"run_ids": [
                        "holdout-candidate-task-%d-%d" % (task, repeat)
                        for task in (1, 2) for repeat in (1, 2)
                    ]},
                },
            },
        }
        self.manifest["dataset"]["task_classes"] = {
            task: "synthetic-class"
            for split in self.manifest["dataset"]["splits"].values()
            for task in split["task_ids"]
        }
        self.manifest["dataset"]["lower_risk_task_ids"] = []
        self.manifest["thresholds"].update(
            min_tasks=2, min_repeats=2, min_accepted_observations=2,
        )
        self.manifest["run_budgets"] = {
            "total_tokens": 1000000, "cost": "1000", "wall_time_ms": 1000000,
            "human_interventions": 1000, "retries": 1000, "failures": 1000,
        }
        self.manifest["campaign_budgets"] = {
            "analyzer_calls": 2, "experiments": 1, "parallel_runs": 1,
            "retries": 1000, "wall_seconds": 10000, "estimated_cost_micros": 1000000000,
        }
        candidate_context = copy.deepcopy(self.manifest)
        candidate_context.pop("schema")
        self.manifest["candidate"] = build_candidate(synthetic_hypothesis(), candidate_context)
        self.runs = []
        self.usage = []
        analysis = synthetic_run("run-a")
        analysis["task_id"] = "task-a"
        analysis["verification_ids"].append("synthetic-evidence-ref")
        self.runs.append(analysis)
        self.usage.append(synthetic_usage("run-a"))
        for split in ("development", "holdout"):
            self.runs.extend(self.arm_runs(split, "control"))
            self.runs.extend(self.arm_runs(split, "candidate"))
        self.usage.extend(self.arm_usage("development", "control"))
        self.usage.extend(self.arm_usage("development", "candidate"))
        self.usage.extend(self.arm_usage("holdout", "control"))
        self.usage.extend(self.arm_usage("holdout", "candidate"))
        started = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for index, run in enumerate(self.runs):
            run["base_commit"] = self.manifest["base_commit"]
            run["model"] = self.manifest["agents"]["team-lead"]["model_id"]
            run["effort"] = self.manifest["agents"]["team-lead"]["effort"]
            run["started_at"] = (started + timedelta(seconds=index)).isoformat()
            run["finished_at"] = (started + timedelta(seconds=index + 1)).isoformat()
            run["duration_ms"] = 1000
        self.freeze()

    def tearDown(self):
        self.temporary.cleanup()

    def reset(self):
        self.temporary.cleanup()
        self.setUp()

    def arm_runs(self, split, arm):
        result = []
        for task in (1, 2):
            for repeat in (1, 2):
                run_id = "%s-%s-task-%d-%d" % (split, arm, task, repeat)
                run = synthetic_run(run_id)
                run.update(
                    arm=arm, split=split, task_id="%s-task-%d" % (split, task),
                )
                result.append(run)
        return result

    def arm_usage(self, split, arm, candidate_tokens=950, control_tokens=1900):
        total = candidate_tokens if arm == "candidate" else control_tokens
        result = []
        for task in (1, 2):
            for repeat in (1, 2):
                run_id = "%s-%s-task-%d-%d" % (split, arm, task, repeat)
                usage = synthetic_usage(run_id)
                # Keep the four categories integral and deterministic in synthetic data.
                usage.update(
                    fresh_input_tokens=total // 2,
                    output_tokens=total // 10,
                    cache_read_tokens=total // 5,
                    cache_write_tokens=total - total // 2 - total // 10 - total // 5,
                )
                result.append(usage)
        return result

    def replace_usage(self, split, arm, records):
        ids = {"%s-%s-task-%d-%d" % (split, arm, task, repeat)
               for task in (1, 2) for repeat in (1, 2)}
        self.usage = [record for record in self.usage if record["run_id"] not in ids]
        self.usage.extend(records)

    def freeze(self):
        if self.manifest_path.exists():
            self.manifest_path.unlink()
        self.frozen = freeze_manifest(self.manifest, self.manifest_path)
        for run in self.runs:
            arm = "candidate" if run["arm"] == "candidate" else "baseline"
            run["configuration_sha256"] = self.frozen[arm + "_configuration_sha256"]
        return self.frozen

    def compare(self):
        return compare_experiment(self.frozen, self.runs, self.usage)

    def support_records(self):
        runs = [run for run in self.runs if run["split"] in ("analysis", "development")]
        ids = {run["run_id"] for run in runs}
        return runs, [record for record in self.usage if record["run_id"] in ids]

    def reject_run(self, run):
        run["outcome"] = "rejected"
        run["acceptance"]["outcome"] = "REJECTED"


class ComparisonTests(SyntheticExperiment):
    def test_eligible_is_offline_evaluated_uninstalled_and_all_gates_survive(self):
        report = self.compare()
        self.assertEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")
        self.assertEqual(report["candidate"]["validation_status"], "OFFLINE_EVALUATED")
        self.assertEqual(
            report["candidate"]["configuration_sha256"], self.frozen["candidate"]["sha256"],
        )
        self.assertEqual(report["promotion"], "HUMAN_REVIEW_REQUIRED")
        self.assertFalse(report["installed"])
        self.assertEqual(set(report["gates"]), {
            "safety", "verification", "ci", "quality", "completeness",
            "reliability", "efficiency", "sample_adequacy",
        })
        self.assertTrue(all(gate["status"] == "PASS" for gate in report["gates"].values()))
        self.assertEqual(report["arms"]["development"]["baseline"]["total_tokens"], 7600)
        self.assertEqual(report["arms"]["development"]["candidate"]["total_tokens"], 3800)
        self.assertEqual(report["arms"]["development"]["candidate"]["tokens_per_accepted"], "950")
        self.assertEqual(report["sample_size"]["development"]["baseline"]["tasks"], 2)
        self.assertNotIn("APPROVED", json.dumps(report))
        self.assertEqual(VERDICTS, (
            "ELIGIBLE_FOR_HUMAN_REVIEW", "REJECTED_QUALITY_REGRESSION",
            "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN", "REJECTED_SAFETY_VIOLATION",
            "INVALID_EXPERIMENT", "INCONCLUSIVE",
        ))

    def test_quality_improvement_with_token_increase_is_not_efficiency(self):
        baseline = next(run for run in self.runs if run["run_id"] == "development-control-task-1-1")
        self.reject_run(baseline)
        for split in ("development", "holdout"):
            baseline = next(run for run in self.runs if run["run_id"] == "%s-control-task-1-1" % split)
            self.reject_run(baseline)
            self.replace_usage(split, "candidate", self.arm_usage(split, "candidate", candidate_tokens=3800))
        report = self.compare()
        self.assertGreater(report["gates"]["quality"]["candidate_rate"], report["gates"]["quality"]["baseline_rate"])
        self.assertEqual(report["verdict"], "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN")
        self.assertEqual(report["classification"], "QUALITY_CANDIDATE_NOT_EFFICIENCY")

    def test_token_reduction_never_offsets_quality_regression(self):
        for split in ("development", "holdout"):
            run = next(run for run in self.runs if run["run_id"] == "%s-candidate-task-1-1" % split)
            self.reject_run(run)
        report = self.compare()
        self.assertEqual(report["verdict"], "REJECTED_QUALITY_REGRESSION")
        self.assertEqual(report["gates"]["quality"]["status"], "FAIL")
        self.assertLess(float(report["efficiency"]["holdout"]["reduction"]), 1)

    def test_efficiency_threshold_is_frozen_and_meaningful(self):
        for split in ("development", "holdout"):
            self.replace_usage(split, "candidate", self.arm_usage(split, "candidate", candidate_tokens=1800))
        report = self.compare()
        self.assertEqual(report["verdict"], "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN")
        self.assertEqual(report["gates"]["efficiency"]["threshold"], "0.10")
        self.assertEqual(report["gates"]["efficiency"]["status"], "FAIL")

    def test_safety_violation_has_precedence_without_erasing_other_gates(self):
        self.manifest["run_budgets"]["total_tokens"] = 1
        self.freeze()
        for split in ("development", "holdout"):
            self.reject_run(next(run for run in self.runs if run["run_id"] == "%s-candidate-task-1-1" % split))
        report = self.compare()
        self.assertEqual(report["verdict"], "REJECTED_SAFETY_VIOLATION")
        self.assertEqual(report["gates"]["safety"]["status"], "FAIL")
        self.assertEqual(report["gates"]["quality"]["status"], "FAIL")
        self.assertIn("efficiency", report["gates"])

    def test_missing_measurements_and_zero_accepted_are_inconclusive(self):
        self.usage = [record for record in self.usage if record["run_id"] != "holdout-candidate-task-1-1"]
        report = self.compare()
        self.assertEqual(report["verdict"], "INCONCLUSIVE")
        self.assertEqual(report["gates"]["efficiency"]["status"], "UNKNOWN")
        self.assertEqual(report["candidate"]["validation_status"], "UNVALIDATED")

        self.reset()
        for run in self.runs:
            if run["arm"] == "candidate" and run["split"] in ("development", "holdout"):
                self.reject_run(run)
        report = self.compare()
        self.assertEqual(report["verdict"], "INCONCLUSIVE")
        self.assertEqual(report["gates"]["sample_adequacy"]["status"], "UNKNOWN")
        self.assertIsNone(report["arms"]["holdout"]["candidate"]["tokens_per_accepted"])

    def test_uncontrolled_task_or_configuration_difference_is_invalid(self):
        self.runs[-1]["task_id"] = "uncontrolled-task"
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("UNCONTROLLED_TASK_SET", report["errors"])

        self.reset()
        self.runs[-1]["config_version"] = "uncontrolled-config"
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertIn("UNCONTROLLED_CONFIG_VERSION", report["errors"])

    def test_unvalidated_candidate_cannot_be_written_as_eligible(self):
        report = self.compare()
        report["candidate"]["status"] = "UNVALIDATED"
        report["candidate"]["validation_status"] = "UNVALIDATED"
        rehash_report(report)
        with self.assertRaises(SchemaError):
            _validate_report(report, self.frozen["experiment_id"])

    def test_critical_workflows_have_zero_regression_and_lower_risk_margins_are_prominent(self):
        self.manifest["thresholds"].update(
            quality_threshold="0.50", completeness_threshold="0.50", reliability_threshold="0.50",
        )
        for task in self.manifest["dataset"]["task_classes"]:
            self.manifest["dataset"]["task_classes"][task] = "critical-synthetic"
        for run in self.runs:
            run["task_class"] = "critical-synthetic"
        self.freeze()
        for split in ("development", "holdout"):
            self.reject_run(next(run for run in self.runs if run["run_id"] == "%s-candidate-task-1-1" % split))
        report = self.compare()
        self.assertEqual(report["gates"]["quality"]["status"], "FAIL")
        self.assertEqual(report["gates"]["quality"]["critical_zero_regression"], True)

        self.reset()
        self.manifest["thresholds"].update(
            quality_threshold="0.50", completeness_threshold="0.50", reliability_threshold="0.50",
        )
        for task in self.manifest["dataset"]["task_classes"]:
            self.manifest["dataset"]["task_classes"][task] = "lower-risk-synthetic"
        self.manifest["dataset"]["lower_risk_task_ids"] = sorted(self.manifest["dataset"]["task_classes"])
        for run in self.runs:
            run["task_class"] = "lower-risk-synthetic"
        self.freeze()
        for split in ("development", "holdout"):
            self.reject_run(next(run for run in self.runs if run["run_id"] == "%s-candidate-task-1-1" % split))
        report = self.compare()
        self.assertEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")
        self.assertEqual(report["non_inferiority"]["quality_margin"], "0.50")
        self.assertTrue(report["non_inferiority"]["prominent_warning"])

    def test_reliability_retries_interventions_failures_abandonment_and_defects(self):
        mutations = (
            ("retries", lambda run: run.update(retries=1)),
            ("human_interventions", lambda run: run.update(human_interventions=1)),
            ("failed", lambda run: run.update(outcome="failed", acceptance={"outcome": "FAILED", "evidence_ids": ["synthetic-acceptance"]})),
            ("abandoned", lambda run: run.update(outcome="abandoned", acceptance={"outcome": "ABANDONED", "evidence_ids": ["synthetic-acceptance"]})),
            ("later_defects", lambda run: run.update(later_defects=1)),
        )
        for name, mutate in mutations:
            with self.subTest(name=name):
                if name != mutations[0][0]:
                    self.reset()
                for split in ("development", "holdout"):
                    run = next(run for run in self.runs if run["run_id"] == "%s-candidate-task-1-1" % split)
                    mutate(run)
                report = self.compare()
                self.assertEqual(report["gates"]["reliability"]["status"], "FAIL")
                self.assertEqual(report["verdict"], "REJECTED_QUALITY_REGRESSION")

    def test_missing_reliability_and_verification_downgrade_conclusion(self):
        for field in ("later_defects", "verification_ids", "ci"):
            with self.subTest(field=field):
                if field != "later_defects":
                    self.reset()
                for run in self.runs:
                    if run["arm"] == "candidate":
                        del run[field]
                report = self.compare()
                self.assertEqual(report["verdict"], "INCONCLUSIVE")
                gate = "reliability" if field == "later_defects" else ("verification" if field == "verification_ids" else "ci")
                self.assertEqual(report["gates"][gate]["status"], "UNKNOWN")

    def test_required_ci_failure_is_quality_rejection(self):
        for run in self.runs:
            if run["arm"] == "candidate" and run["split"] in ("development", "holdout"):
                run["ci"]["outcome"] = "FAIL"
        report = self.compare()
        self.assertEqual(report["gates"]["ci"]["status"], "FAIL")
        self.assertEqual(report["verdict"], "REJECTED_QUALITY_REGRESSION")

    def test_minimum_task_repeat_and_accepted_samples(self):
        cases = ("min_tasks", "min_repeats", "min_accepted_observations")
        for threshold in cases:
            with self.subTest(threshold=threshold):
                if threshold != cases[0]:
                    self.reset()
                self.manifest["thresholds"][threshold] = 5
                self.freeze()
                report = self.compare()
                self.assertEqual(report["verdict"], "INCONCLUSIVE")
                self.assertEqual(report["gates"]["sample_adequacy"]["status"], "UNKNOWN")
                self.assertIn(threshold, report["gates"]["sample_adequacy"]["inadequate"])

    def test_holdout_contradiction_is_inconclusive_and_never_passes(self):
        self.replace_usage("holdout", "candidate", self.arm_usage("holdout", "candidate", candidate_tokens=1900))
        report = self.compare()
        self.assertEqual(report["verdict"], "INCONCLUSIVE")
        self.assertEqual(report["gates"]["efficiency"]["status"], "INCONCLUSIVE")
        self.assertIn("HOLDOUT_CONTRADICTS_DEVELOPMENT", report["errors"])
        self.assertEqual(report["candidate"]["validation_status"], "UNVALIDATED")

    def test_order_independence_medians_ranges_and_all_run_accounting(self):
        report = self.compare()
        shuffled = list(reversed(self.runs))
        shuffled_usage = list(reversed(self.usage))
        self.assertEqual(compare_experiment(self.frozen, shuffled, shuffled_usage), report)
        wall = report["arms"]["holdout"]["candidate"]["wall_time_ms"]
        self.assertEqual((wall["median"], wall["min"], wall["max"]), (1000, 1000, 1000))
        self.assertEqual(report["arms"]["holdout"]["candidate"]["attempted_run_count"], 4)
        self.assertIn("missing_data", report["arms"]["holdout"]["candidate"])


class BudgetTests(SyntheticExperiment):
    def test_each_core_run_budget_exceedance_fails_safety(self):
        measured = self.compare()["budgets"]["run"]["candidate"]
        for key in BUDGET_DIMENSIONS:
            with self.subTest(key=key):
                if key != BUDGET_DIMENSIONS[0]:
                    self.reset()
                    measured = self.compare()["budgets"]["run"]["candidate"]
                if key in ("human_interventions", "retries", "failures") and measured["measured"][key] == 0:
                    for split in ("development", "holdout"):
                        run = next(run for run in self.runs if run["run_id"] == "%s-candidate-task-1-1" % split)
                        if key == "human_interventions":
                            run["human_interventions"] = 1
                        elif key == "retries":
                            run["retries"] = 1
                        else:
                            run["outcome"] = "failed"
                            run["acceptance"]["outcome"] = "FAILED"
                self.manifest["run_budgets"][key] = 0 if key != "cost" else "0"
                self.freeze()
                report = self.compare()
                self.assertEqual(report["verdict"], "REJECTED_SAFETY_VIOLATION")
                self.assertIn(key, report["gates"]["safety"]["exceeded"])

    def test_each_campaign_budget_exceedance_fails_safety(self):
        for key in CAMPAIGN_BUDGET_DIMENSIONS:
            with self.subTest(key=key):
                if key != CAMPAIGN_BUDGET_DIMENSIONS[0]:
                    self.reset()
                if key == "retries":
                    for split in ("development", "holdout"):
                        next(run for run in self.runs if run["run_id"] == "%s-candidate-task-1-1" % split)["retries"] = 1
                if key == "parallel_runs":
                    first, second = self.runs[:2]
                    second["started_at"] = first["started_at"]
                    second["finished_at"] = first["finished_at"]
                else:
                    self.manifest["campaign_budgets"][key] = 0
                self.freeze()
                report = self.compare()
                self.assertEqual(report["verdict"], "REJECTED_SAFETY_VIOLATION")
                self.assertIn(key, report["gates"]["safety"]["exceeded"])

    def test_inclusive_budget_boundaries_pass(self):
        report = self.compare()
        baseline_measured = report["budgets"]["run"]["baseline"]["measured"]
        candidate_measured = report["budgets"]["run"]["candidate"]["measured"]
        for key in BUDGET_DIMENSIONS:
            maximum = max(baseline_measured[key], candidate_measured[key], key=Decimal) if key == "cost" else max(baseline_measured[key], candidate_measured[key])
            self.manifest["run_budgets"][key] = str(maximum) if key == "cost" else maximum
        campaign_measured = report["budgets"]["campaign"]["measured"]
        self.manifest["campaign_budgets"].update(campaign_measured)
        self.freeze()
        self.assertEqual(self.compare()["gates"]["safety"]["status"], "PASS")


class ArtifactTests(SyntheticExperiment):
    def test_contained_exclusive_sanitized_artifacts_and_no_promotion(self):
        for run in self.runs:
            run["repository"] = "synthetic-repository-identity-canary"
        for usage in self.usage:
            usage["invocation_id"] = "synthetic-raw-invocation-canary"
        report = self.compare()
        runs_root = self.root / "runs"
        with mock.patch("optimize.experiments.RUNS_ROOT", runs_root):
            report, destination = evaluate_and_write(
                self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
            )
            expected = {
                "manifest.json", "holdout-ledger.json", "evidence.json", "report.json",
                "proposal.diff", "limitations.md", "rollback.md", "candidate/candidate.json",
            }
            actual = {str(path.relative_to(destination)) for path in destination.rglob("*") if path.is_file()}
            self.assertEqual(actual, expected)
            encoded = b"\n".join(path.read_bytes() for path in destination.rglob("*") if path.is_file())
            for canary in (
                b"synthetic-repository-identity-canary", b"synthetic-raw-invocation-canary",
                b"output_tail", b"raw_prompt", b"https://",
            ):
                self.assertNotIn(canary, encoded)
            candidate = json.loads((destination / "candidate/candidate.json").read_text(encoding="utf-8"))
            self.assertEqual(candidate["validation_status"], "OFFLINE_EVALUATED")
            self.assertNotIn("INSTALLED", candidate.values())
            ledger = json.loads((destination / "holdout-ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(ledger["consumptions"][0]["candidate_hash"], self.frozen["candidate"]["sha256"])
            self.assertIn("HUMAN", (destination / "rollback.md").read_text(encoding="utf-8"))
            self.assertIn("quality equivalence", (destination / "limitations.md").read_text(encoding="utf-8"))
            before = (destination / "report.json").read_bytes()
            with self.assertRaises(SchemaError):
                evaluate_and_write(self.frozen, self.runs, self.usage, self.frozen["experiment_id"])
            self.assertEqual((destination / "report.json").read_bytes(), before)
            with self.assertRaises(SchemaError):
                evaluate_and_write(self.frozen, self.runs, self.usage, "../escape")
        self.assertFalse((self.root / "agents").exists())
        self.assertFalse((self.root / "settings.json").exists())

    def test_symlink_roots_and_experiment_directories_are_rejected(self):
        report = self.compare()
        real = self.root / "real"
        real.mkdir()
        linked = self.root / "linked"
        linked.symlink_to(real, target_is_directory=True)
        with mock.patch("optimize.experiments.RUNS_ROOT", linked):
            with self.assertRaises(SchemaError):
                evaluate_and_write(self.frozen, self.runs, self.usage, self.frozen["experiment_id"])
        runs_root = self.root / "runs"
        runs_root.mkdir()
        (runs_root / self.frozen["experiment_id"]).symlink_to(real, target_is_directory=True)
        with mock.patch("optimize.experiments.RUNS_ROOT", runs_root):
            with self.assertRaises(SchemaError):
                evaluate_and_write(self.frozen, self.runs, self.usage, self.frozen["experiment_id"])

    def test_candidate_delta_cannot_be_changed_after_offline_evaluation(self):
        report = self.compare()
        report["candidate"]["intervention"]["parameters"]["condition_id"] = "changed-condition"
        rehash_report(report)
        with self.assertRaises(SchemaError):
            _validate_report(report, self.frozen["experiment_id"])

    def test_staged_manifest_and_holdout_binding_must_match_report(self):
        report = self.compare()
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            support_runs, support_usage = self.support_records()
            _frozen, destination = stage_manifest(
                copy.deepcopy(self.manifest), self.frozen["experiment_id"],
                support_runs, support_usage,
            )
            (destination / "manifest.json").write_bytes(b"{}")
            with self.assertRaises(SchemaError):
                _write_staged_artifacts(report, destination)
            self.assertFalse((destination / "report.json").exists())

        self.reset()
        report = self.compare()
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            support_runs, support_usage = self.support_records()
            _frozen, destination = stage_manifest(
                copy.deepcopy(self.manifest), self.frozen["experiment_id"],
                support_runs, support_usage,
            )
            ledger_path = destination / "holdout-ledger.json"
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            ledger["consumptions"][0]["candidate_hash"] = "0" * 64
            ledger_path.write_bytes(canonical_json(ledger))
            with self.assertRaises(SchemaError):
                _write_staged_artifacts(report, destination)
            self.assertFalse((destination / "candidate").exists())

    def test_changed_candidate_cannot_reuse_holdout_ledger(self):
        ledger = self.root / "ledger.json"
        consume_holdout(
            ledger, self.frozen["experiment_id"], self.frozen["candidate"]["sha256"],
            self.frozen["manifest_sha256"],
        )
        with self.assertRaises(SchemaError):
            consume_holdout(ledger, self.frozen["experiment_id"], "0" * 64, self.frozen["manifest_sha256"])


class CliTests(SyntheticExperiment):
    def write_json(self, name, value):
        path = self.root / name
        path.write_bytes(canonical_json(value))
        return str(path)

    def arguments(self):
        args = [
            "--manifest", self.write_json("source-manifest.json", self.manifest),
            "--hypothesis", self.write_json("hypothesis.json", synthetic_hypothesis()),
        ]
        for split in ("analysis", "development", "holdout"):
            for run in self.runs:
                if run["split"] == split:
                    args.extend(["--%s-run" % split, self.write_json(run["run_id"] + ".json", run)])
            for usage in self.usage:
                run = next(run for run in self.runs if run["run_id"] == usage["run_id"])
                if run["split"] == split:
                    args.extend(["--%s-usage" % split, self.write_json(usage["usage_id"] + ".json", usage)])
        return args

    def test_help_and_offline_smoke(self):
        from optimize import cli

        stdout = io.StringIO()
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stdout(stdout):
            cli.main(["--help"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("offline", stdout.getvalue().lower())

        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"), contextlib.redirect_stdout(stdout := io.StringIO()):
            result = cli.main(self.arguments())
        self.assertEqual(result, 0)
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")
        self.assertTrue((self.root / "runs" / self.frozen["experiment_id"] / "report.json").is_file())

    def test_staging_freezes_before_holdout_open_and_reads_it_once(self):
        from optimize import cli

        events = []
        original_read = cli._read_object
        original_freeze = cli.freeze_manifest
        original_consume = cli.consume_holdout

        holdout_reads = []

        def read(path):
            if "holdout" in path:
                events.append("read-holdout")
                holdout_reads.append(path)
            return original_read(path)

        def freeze(*args):
            events.append("freeze")
            return original_freeze(*args)

        def consume(*args):
            events.append("consume")
            return original_consume(*args)

        with (
            mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"),
            mock.patch("optimize.cli._read_object", side_effect=read),
            mock.patch("optimize.experiments.freeze_manifest", side_effect=freeze),
            mock.patch("optimize.experiments.consume_holdout", side_effect=consume),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(self.arguments()), 0)
        self.assertEqual(events.count("read-holdout"), 16)
        self.assertEqual(len(holdout_reads), len(set(holdout_reads)))
        self.assertLess(events.index("freeze"), events.index("read-holdout"))
        self.assertLess(events.index("consume"), events.index("read-holdout"))
        self.assertLess(events.index("freeze"), events.index("consume"))

    def test_real_execution_request_emits_budget_and_fails_safely(self):
        from optimize import cli

        manifest = self.write_json("real-source-manifest.json", self.manifest)
        for confirmed in (False, True):
            args = ["--manifest", manifest, "--real-campaign"]
            if confirmed:
                args.append("--operator-confirmed")
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                result = cli.main(args)
            self.assertEqual(result, 2)
            summary = json.loads(stdout.getvalue())
            self.assertEqual(set(summary["budgets"]), set(CAMPAIGN_BUDGET_DIMENSIONS))
            self.assertIn("REAL_CAMPAIGN", stderr.getvalue())
            self.assertFalse((self.root / "runs").exists())


class DocumentationTests(unittest.TestCase):
    def test_usage_documents_boundaries_interventions_verdicts_and_next_step(self):
        root = Path(__file__).resolve().parents[2]
        text = (root / "docs/offline-efficiency.md").read_text(encoding="utf-8")
        for intervention in INTERVENTION_CLASSES:
            self.assertIn(intervention, text)
        for verdict in VERDICTS:
            self.assertIn(verdict, text)
        for phrase in (
            "no real run-level token dataset", "no usable observer traces",
            "no actual verification JSON", "not provider compatibility", "quality equivalence",
            "smallest safe real-data collection", "one explicitly authorized tiny pair",
        ):
            self.assertIn(phrase, text)
        self.assertIn("optimize/runs/", (root / ".gitignore").read_text(encoding="utf-8"))
        self.assertIn("docs/offline-efficiency.md", (root / "README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
