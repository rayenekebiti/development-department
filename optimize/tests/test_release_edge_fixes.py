"""Combined security and correctness edge-case regressions; all data is synthetic."""
import contextlib
import copy
import io
import json
import unittest
from unittest import mock

from optimize import cli
from optimize.aggregation import aggregate_arm
import optimize.experiments as experiments
from optimize.schemas import SchemaError, validate_run_record
from optimize.tests.test_experiments import SyntheticExperiment
from optimize.tests.test_schemas import synthetic_run, synthetic_usage


class LinkedUsageMarkerTests(SyntheticExperiment):
    def test_linked_run_and_agent_usage_cannot_erase_usage_markers(self):
        for scope in ("run", "agent"):
            for marker_form in ("explicit", "inferred"):
                with self.subTest(scope=scope, marker_form=marker_form):
                    self.reset()
                    run = next(run for run in self.runs if run["run_id"] == "run-a")
                    record = next(record for record in self.usage if record["run_id"] == "run-a")
                    if marker_form == "explicit":
                        run["usage_ids"] = []
                        run["missing_data"].append("usage")
                    else:
                        del run["usage_ids"]
                    if scope == "agent":
                        agent = {
                            "agent_id": "synthetic-analysis-lead",
                            "role": "team-lead",
                            "classification": "lead",
                        }
                        run["agents"] = [agent]
                        record.update(scope="agent", agent=agent)

                    aggregate = aggregate_arm([run], [record])
                    self.assertFalse(aggregate["usage_complete"])
                    self.assertEqual(aggregate["missing_data"]["usage"], 1)
                    self.assertTrue(all(value is None for value in aggregate["token_totals"].values()))
                    self.assertIsNone(aggregate["total_cost"])
                    self.assertIsNone(aggregate["tokens_per_accepted"])
                    self.assertIsNone(aggregate["cost_per_accepted"])

                    report = self.compare()
                    self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
                    self.assertEqual(report["errors"], ["INSUFFICIENT_GENUINE_CANDIDATE_SUPPORT"])
                    with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
                        with self.assertRaises(SchemaError) as caught:
                            experiments.evaluate_and_write(
                                self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
                            )
                    self.assertEqual(str(caught.exception), "INSUFFICIENT_GENUINE_CANDIDATE_SUPPORT")
                    self.assertFalse((self.root / "runs" / self.frozen["experiment_id"]).exists())
                    self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())


class AnalysisBundleReconciliationTests(SyntheticExperiment):
    def add_analysis_run(self, run_id, arm="control", task_id="task-a", declare=True):
        declared = self.manifest["dataset"]["splits"]["analysis"]
        if declare:
            declared["run_ids"].append(run_id)
            declared["arms"]["candidate" if arm == "candidate" else "baseline"]["run_ids"].append(run_id)
        run = copy.deepcopy(next(run for run in self.runs if run["run_id"] == "run-a"))
        run.update(run_id=run_id, arm=arm, task_id=task_id, usage_ids=["usage-" + run_id])
        record = copy.deepcopy(next(record for record in self.usage if record["run_id"] == "run-a"))
        record.update(usage_id="usage-" + run_id, run_id=run_id)
        self.runs.append(run)
        self.usage.append(record)
        return run, record

    def assert_analysis_record_rejected_before_staging(self, code):
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertEqual(report["errors"], [code])
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            with self.assertRaises(SchemaError) as caught:
                experiments.evaluate_and_write(
                    self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
                )
            self.assertEqual(str(caught.exception), code)
        self.assertFalse((self.root / "runs" / self.frozen["experiment_id"]).exists())
        self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())

        inputs = self.root / "cli-inputs"
        inputs.mkdir()

        def write(name, value):
            path = inputs / name
            path.write_text(json.dumps(value), encoding="utf-8")
            return str(path)

        args = ["--manifest", write("manifest.json", self.manifest)]
        by_run = {item["run_id"]: item for item in self.runs}
        for split in ("analysis", "development", "holdout"):
            for item in self.runs:
                if item["split"] == split:
                    args.extend(["--%s-run" % split, write(item["run_id"] + ".json", item)])
            for item in self.usage:
                if by_run[item["run_id"]]["split"] == split:
                    args.extend(["--%s-usage" % split, write(item["usage_id"] + ".json", item)])
        reads = []
        original_read = cli._read_object

        def tracked_read(path):
            reads.append(str(path))
            return original_read(path)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"),
            mock.patch("optimize.cli._read_object", side_effect=tracked_read),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = cli.main(args)
        self.assertEqual(result, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue().strip(), code)
        self.assertFalse(any("holdout" in path for path in reads))
        self.assertFalse((self.root / "runs" / self.frozen["experiment_id"]).exists())
        self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())

    def test_unsupported_analysis_arm_is_rejected_before_staging(self):
        self.add_analysis_run("declared-analysis", arm="unexpected-arm")
        self.freeze()
        self.assert_analysis_record_rejected_before_staging("UNCONTROLLED_ARM")

    def test_undeclared_unsupported_analysis_run_is_rejected_before_staging(self):
        self.add_analysis_run("undeclared-analysis", arm="unexpected-arm", declare=False)
        self.assert_analysis_record_rejected_before_staging("UNDECLARED_SPLIT_RECORD")

    def test_undeclared_analysis_record_membership_is_rejected_before_staging(self):
        for field in ("run_id", "task_id"):
            with self.subTest(field=field):
                self.reset()
                if field == "run_id":
                    self.add_analysis_run("undeclared-analysis", declare=False)
                else:
                    self.add_analysis_run("declared-analysis", task_id="undeclared-task")
                    self.freeze()
                self.assert_analysis_record_rejected_before_staging("UNDECLARED_SPLIT_RECORD")

    def test_omitted_expensive_analysis_run_is_invalid_before_holdout_consumption(self):
        run, record = self.add_analysis_run("run-expensive-analysis")
        run["retries"] = 1001
        record.update(
            fresh_input_tokens=1000000000, output_tokens=0,
            cache_read_tokens=0, cache_write_tokens=0,
        )
        # Its cost, wall time, retries, and overlap all disappear if omission is accepted.
        self.manifest["campaign_budgets"]["wall_seconds"] = 17
        self.freeze()
        self.runs = [item for item in self.runs if item["run_id"] != run["run_id"]]
        self.usage = [item for item in self.usage if item["run_id"] != run["run_id"]]

        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertEqual(report["errors"], ["DECLARED_RUN_SET_MISMATCH"])
        with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
            with self.assertRaises(SchemaError) as caught:
                experiments.evaluate_and_write(
                    self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
                )
            self.assertEqual(str(caught.exception), "DECLARED_RUN_SET_MISMATCH")
            with self.assertRaises(SchemaError) as caught:
                experiments.stage_manifest(
                    copy.deepcopy(self.manifest), self.manifest["experiment_id"], *self.support_records(),
                )
            self.assertEqual(str(caught.exception), "DECLARED_RUN_SET_MISMATCH")
        self.assertFalse((self.root / "runs" / self.frozen["experiment_id"]).exists())
        self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())

        inputs = self.root / "cli-inputs"
        inputs.mkdir()

        def write(name, value):
            path = inputs / name
            path.write_text(json.dumps(value), encoding="utf-8")
            return str(path)

        args = ["--manifest", write("manifest.json", self.manifest)]
        by_run = {item["run_id"]: item for item in self.runs}
        for split in ("analysis", "development", "holdout"):
            for item in self.runs:
                if item["split"] == split:
                    args.extend(["--%s-run" % split, write(item["run_id"] + ".json", item)])
            for item in self.usage:
                if by_run[item["run_id"]]["split"] == split:
                    args.extend(["--%s-usage" % split, write(item["usage_id"] + ".json", item)])
        reads = []
        original_read = cli._read_object

        def tracked_read(path):
            reads.append(str(path))
            return original_read(path)

        stderr = io.StringIO()
        with (
            mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"),
            mock.patch("optimize.cli._read_object", side_effect=tracked_read),
            contextlib.redirect_stderr(stderr),
        ):
            result = cli.main(args)
        self.assertEqual(result, 2)
        self.assertEqual(stderr.getvalue().strip(), "DECLARED_RUN_SET_MISMATCH")
        self.assertFalse(any("holdout" in path for path in reads))
        self.assertFalse((self.root / "runs" / self.frozen["experiment_id"]).exists())
        self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())

    def test_analysis_repeat_multiplicity_is_checked_when_both_arms_are_declared(self):
        self.add_analysis_run("run-candidate-analysis", arm="candidate")
        self.add_analysis_run("run-extra-baseline-analysis")
        self.freeze()
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertEqual(report["errors"], ["REPEAT_MULTIPLICITY_MISMATCH"])


class DeclarationOnlyPersistenceTests(SyntheticExperiment):
    def test_declaration_only_candidates_never_persist_with_or_without_status(self):
        for include_status in (False, True):
            with self.subTest(include_status=include_status):
                self.reset()
                candidate = {
                    "intervention": copy.deepcopy(self.manifest["candidate"]["intervention"]),
                    "validation_status": "UNVALIDATED",
                }
                if include_status:
                    candidate["status"] = "UNVALIDATED"
                self.manifest["candidate"] = candidate
                self.freeze()
                report = self.compare()
                self.assertEqual(report["verdict"], "INCONCLUSIVE")
                self.assertEqual(report["errors"], ["INSUFFICIENT_GENUINE_CANDIDATE_SUPPORT"])
                with mock.patch("optimize.experiments.RUNS_ROOT", self.root / "runs"):
                    with self.assertRaises(SchemaError) as caught:
                        experiments.evaluate_and_write(
                            self.frozen, self.runs, self.usage, self.frozen["experiment_id"],
                        )
                self.assertEqual(str(caught.exception), "INSUFFICIENT_GENUINE_CANDIDATE_SUPPORT")
                self.assertFalse((self.root / "runs" / self.frozen["experiment_id"]).exists())
                self.assertFalse((self.root / "runs" / "holdout-ledgers").exists())


class IndependentCampaignDimensionTests(SyntheticExperiment):
    def test_known_exceedance_survives_unknown_parallel_timing(self):
        self.manifest["campaign_budgets"]["analyzer_calls"] = 0
        self.freeze()
        del self.runs[0]["started_at"]
        report = self.compare()
        campaign = report["budgets"]["campaign"]
        self.assertEqual(campaign["measured"]["analyzer_calls"], 1)
        self.assertIsNone(campaign["measured"]["parallel_runs"])
        self.assertEqual(campaign["status"], "FAIL")
        self.assertEqual(campaign["exceeded"], ["analyzer_calls"])
        self.assertEqual(campaign["unknown"], ["parallel_runs"])
        self.assertEqual(report["gates"]["safety"]["status"], "FAIL")
        self.assertEqual(report["gates"]["safety"]["exceeded"], ["analyzer_calls"])
        self.assertEqual(report["gates"]["safety"]["unknown"], ["parallel_runs"])
        self.assertEqual(report["verdict"], "REJECTED_SAFETY_VIOLATION")


class ZeroBaselineEfficiencyTests(SyntheticExperiment):
    def test_complete_zero_token_baselines_fail_strict_efficiency(self):
        for record in self.usage:
            if record["run_id"] != "run-a":
                for key in (
                    "fresh_input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                ):
                    record[key] = 0
        report = self.compare()
        for split in ("development", "holdout"):
            efficiency = report["efficiency"][split]
            self.assertEqual(efficiency["baseline_tokens_per_accepted_exact"], {
                "numerator": 0, "denominator": 1,
            })
            self.assertEqual(efficiency["candidate_tokens_per_accepted_exact"], {
                "numerator": 0, "denominator": 1,
            })
            self.assertIsNone(efficiency["reduction_exact"])
        self.assertEqual(report["gates"]["efficiency"]["status"], "FAIL")
        self.assertEqual(
            report["gates"]["efficiency"]["reasons"],
            ["FROZEN_MEANINGFUL_TOKEN_REDUCTION_NOT_MET"],
        )
        self.assertEqual(report["verdict"], "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN")

    def test_zero_accepted_denominator_remains_unknown(self):
        for run in self.runs:
            if run["arm"] == "candidate" and run["split"] in ("development", "holdout"):
                self.reject_run(run)
        report = self.compare()
        self.assertEqual(report["gates"]["efficiency"]["status"], "UNKNOWN")
        self.assertEqual(report["verdict"], "INCONCLUSIVE")


class LegitimateTelemetryMarkerTests(SyntheticExperiment):
    def test_explicit_linked_telemetry_markers_do_not_invalidate_comparison(self):
        for marker in ("workflow_phase", "invocations", "agent_telemetry"):
            with self.subTest(marker=marker):
                self.reset()
                run = next(run for run in self.runs if run["run_id"] == "run-a")
                if marker == "agent_telemetry":
                    run["agents"] = [{
                        "agent_id": "synthetic-analysis-lead",
                        "role": "team-lead",
                        "classification": "lead",
                    }]
                run["missing_data"].append(marker)
                report = self.compare()
                self.assertNotEqual(report["verdict"], "INVALID_EXPERIMENT")
                self.assertEqual(report["verdict"], "ELIGIBLE_FOR_HUMAN_REVIEW")

    def test_markers_suppress_only_phase_invocation_and_agent_aggregates(self):
        run = synthetic_run()
        agent = {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"}
        run["agents"] = [agent]
        run["usage_ids"] = ["usage-run-a", "usage-lead"]
        run["missing_data"] = ["workflow_phase", "invocations", "agent_telemetry"]
        total = synthetic_usage()
        attribution = synthetic_usage(usage_id="usage-lead")
        attribution.update(scope="agent", agent=agent)
        result = aggregate_arm([run], [total, attribution])
        self.assertTrue(result["usage_complete"])
        self.assertEqual(result["total_tokens"], 1900)
        self.assertEqual(result["total_cost"], "0.008355")
        self.assertEqual(result["agent_totals"], {"lead": None, "subagent": None, "by_agent": {}})
        self.assertEqual(result["fact_labels"]["agent_totals"], "UNKNOWN")
        self.assertEqual(result["missing_data"]["agent_attribution"], 1)
        self.assertEqual(result["by_workflow_phase"], {})
        self.assertEqual(result["invocation_counts"], {
            "total": 0, "unique": 0, "missing": 1, "by_phase": {},
        })


class MalformedMarkerTests(SyntheticExperiment):
    def test_every_non_string_marker_has_a_fixed_schema_error(self):
        for marker in ({}, [], 1, None, True):
            with self.subTest(marker_type=type(marker).__name__):
                run = synthetic_run()
                run["missing_data"] = [marker]
                with self.assertRaises(SchemaError) as caught:
                    validate_run_record(run)
                self.assertEqual(str(caught.exception), "INVALID_MISSING_DATA_MARKER")

    def test_malformed_marker_is_invalid_in_compare_and_cli(self):
        run = next(run for run in self.runs if run["run_id"] == "run-a")
        run["missing_data"] = [{}]
        report = self.compare()
        self.assertEqual(report["verdict"], "INVALID_EXPERIMENT")
        self.assertEqual(report["errors"], ["INVALID_MISSING_DATA_MARKER"])

        manifest_path = self.root / "source-manifest.json"
        run_path = self.root / "malformed-run.json"
        manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        run_path.write_text(json.dumps(run), encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = cli.main([
                "--manifest", str(manifest_path), "--analysis-run", str(run_path),
            ])
        self.assertEqual(result, 2)
        self.assertEqual(stderr.getvalue().strip(), "INVALID_MISSING_DATA_MARKER")


class ExactMedianTests(unittest.TestCase):
    def test_huge_timing_retry_and_intervention_medians_never_use_floats(self):
        huge = 10 ** 400
        runs = [synthetic_run("run-a"), synthetic_run("run-b")]
        usage = [synthetic_usage("run-a"), synthetic_usage("run-b")]
        for index, run in enumerate(runs):
            run["duration_ms"] = huge
            run["retries"] = huge + index
            run["human_interventions"] = huge + index
        result = aggregate_arm(runs, usage)
        self.assertEqual(result["wall_time_ms"]["median"], huge)
        self.assertIsInstance(result["wall_time_ms"]["median"], int)
        self.assertEqual(result["retry_totals"]["median"], {
            "numerator": 2 * huge + 1, "denominator": 2,
        })
        self.assertEqual(result["intervention_totals"]["median"], {
            "numerator": 2 * huge + 1, "denominator": 2,
        })

    def test_normal_integral_and_nonintegral_medians_remain_exact(self):
        runs = [synthetic_run("run-a"), synthetic_run("run-b")]
        usage = [synthetic_usage("run-a"), synthetic_usage("run-b")]
        runs[0].update(duration_ms=1, retries=1, human_interventions=2)
        runs[1].update(duration_ms=3, retries=2, human_interventions=4)
        result = aggregate_arm(runs, usage)
        self.assertEqual(result["wall_time_ms"]["median"], 2)
        self.assertIsInstance(result["wall_time_ms"]["median"], int)
        self.assertEqual(result["retry_totals"]["median"], {"numerator": 3, "denominator": 2})
        self.assertEqual(result["intervention_totals"]["median"], 3)


if __name__ == "__main__":
    unittest.main()
