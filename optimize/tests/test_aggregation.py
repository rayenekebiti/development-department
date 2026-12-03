import copy
import random
import unittest

from optimize.aggregation import LABELS, aggregate_arm, check_run_budget
from optimize.schemas import SchemaError
from optimize.tests.test_schemas import MISSING, synthetic_run, synthetic_usage


class AggregationTests(unittest.TestCase):
    def test_exact_four_category_cost_and_all_run_accepted_ratio(self):
        result = aggregate_arm([synthetic_run()], [synthetic_usage()])
        self.assertEqual(LABELS, ("OBSERVED", "DERIVED", "HYPOTHESIZED", "UNKNOWN"))
        self.assertEqual(result["token_totals"], {
            "fresh_input_tokens": 1000,
            "output_tokens": 200,
            "cache_read_tokens": 300,
            "cache_write_tokens": 400,
            "total_tokens": 1900,
        })
        # Cache reads are priced separately and are neither free nor fresh input.
        self.assertEqual(result["total_cost"], "0.008355")
        self.assertEqual(result["tokens_per_accepted"], "1900")
        self.assertEqual(result["cost_per_accepted"], "0.008355")
        self.assertEqual(result["fact_labels"]["total_cost"], "DERIVED")

    def test_failed_abandoned_timed_out_retried_and_intervention_runs_stay_in_totals(self):
        outcomes = ["accepted", "rejected", "failed", "abandoned", "timed_out"]
        runs = []
        usage = []
        for index, outcome in enumerate(outcomes):
            run = synthetic_run("run-%d" % index, outcome)
            run["retries"] = index
            run["human_interventions"] = 10 if outcome == "failed" else 0
            run["duration_ms"] = 1000 + index * 100
            runs.append(run)
            usage.append(synthetic_usage("run-%d" % index))
        result = aggregate_arm(runs, usage)
        self.assertEqual(result["attempted_run_count"], 5)
        self.assertEqual(result["accepted_count"], 1)
        self.assertEqual(result["outcome_counts"], {
            "accepted": 1, "rejected": 1, "failed": 1, "abandoned": 1, "timed_out": 1
        })
        self.assertEqual(result["token_totals"]["total_tokens"], 9500)
        self.assertEqual(result["tokens_per_accepted"], "9500")
        self.assertEqual(result["retry_totals"]["total_retries"], 10)
        self.assertEqual(result["intervention_totals"]["total_human_interventions"], 10)
        self.assertEqual(result["failure_count"], 1)
        self.assertEqual(result["abandonment_count"], 1)
        self.assertEqual(result["wall_time_ms"], {"median": 1200, "min": 1000, "max": 1400, "missing": 0})

    def test_zero_accepted_and_any_missing_usage_are_unknown_not_zero(self):
        run = synthetic_run(outcome="failed")
        result = aggregate_arm([run], [synthetic_usage()])
        self.assertIsNone(result["tokens_per_accepted"])
        self.assertEqual(result["fact_labels"]["tokens_per_accepted"], "UNKNOWN")

        runs = [synthetic_run("run-a"), synthetic_run("run-b")]
        result = aggregate_arm(runs, [synthetic_usage("run-a")])
        self.assertEqual(set(result["token_totals"]), {
            "fresh_input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens"
        })
        self.assertTrue(all(value is None for value in result["token_totals"].values()))
        self.assertIsNone(result["total_cost"])
        self.assertEqual(result["missing_data"]["usage"], 1)
        self.assertEqual(result["fact_labels"]["total_tokens"], "UNKNOWN")

    def test_input_order_independence_and_exact_decimal_median(self):
        runs = [synthetic_run("run-%d" % i) for i in range(4)]
        usage = [synthetic_usage("run-%d" % i) for i in range(4)]
        for index, run in enumerate(runs):
            run["duration_ms"] = 1000 + index * 111
        expected = aggregate_arm(runs, usage)
        shuffled_runs = copy.deepcopy(runs)
        shuffled_usage = copy.deepcopy(usage)
        random.Random(42).shuffle(shuffled_runs)
        random.Random(7).shuffle(shuffled_usage)
        self.assertEqual(aggregate_arm(shuffled_runs, shuffled_usage), expected)
        self.assertEqual(expected["wall_time_ms"]["median"], {"numerator": 2333, "denominator": 2})

    def test_measured_agents_lead_subagent_and_retries_are_separate(self):
        run = synthetic_run()
        run["agents"] = [
            {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"},
            {"agent_id": "worker-a", "role": "builder", "classification": "subagent"},
        ]
        run["usage_ids"] = ["usage-run-a", "usage-lead", "usage-worker"]
        total = synthetic_usage()
        lead = synthetic_usage(usage_id="usage-lead")
        lead.update({
            "scope": "agent",
            "agent": {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"},
            "fresh_input_tokens": 600,
            "output_tokens": 100,
            "cache_read_tokens": 100,
            "cache_write_tokens": 100,
        })
        worker = synthetic_usage(usage_id="usage-worker")
        worker.update({
            "scope": "agent",
            "agent": {"agent_id": "worker-a", "role": "builder", "classification": "subagent"},
            "fresh_input_tokens": 400,
            "output_tokens": 100,
            "cache_read_tokens": 200,
            "cache_write_tokens": 300,
        })
        result = aggregate_arm([run], [total, lead, worker])
        self.assertEqual(result["token_totals"]["total_tokens"], 1900)
        self.assertEqual(result["agent_totals"]["lead"]["total_tokens"], 900)
        self.assertEqual(result["agent_totals"]["subagent"]["total_tokens"], 1000)
        self.assertEqual(result["agent_totals"]["by_agent"]["worker-a"]["total_tokens"], 1000)

        no_agents = aggregate_arm([synthetic_run()], [synthetic_usage()])
        self.assertIsNone(no_agents["agent_totals"]["lead"])
        self.assertEqual(no_agents["fact_labels"]["agent_totals"], "UNKNOWN")

    def test_partial_agent_only_usage_is_not_a_complete_run_total(self):
        run = synthetic_run()
        run["agents"] = [
            {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"},
            {"agent_id": "worker-a", "role": "builder", "classification": "subagent"},
        ]
        run["usage_ids"] = ["usage-lead"]
        lead = synthetic_usage(usage_id="usage-lead")
        lead.update({
            "scope": "agent",
            "agent": {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"},
        })
        result = aggregate_arm([run], [lead])
        self.assertFalse(result["usage_complete"])
        self.assertEqual(result["missing_data"]["usage"], 1)
        self.assertTrue(all(value is None for value in result["token_totals"].values()))
        self.assertIsNone(result["total_cost"])
        self.assertIsNone(result["tokens_per_accepted"])
        self.assertIsNone(result["cost_per_accepted"])
        budget = check_run_budget(result, {
            "total_tokens": 10000, "cost": "1", "wall_time_ms": 10000,
            "human_interventions": 1, "retries": 1, "failures": 1,
        })
        self.assertEqual(budget["status"], "UNKNOWN")
        self.assertEqual(budget["unknown"], ["cost", "total_tokens"])

    def test_complete_agent_only_usage_and_exact_run_reconciliation(self):
        run = synthetic_run()
        run["agents"] = [
            {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"},
            {"agent_id": "worker-a", "role": "builder", "classification": "subagent"},
        ]
        run["usage_ids"] = ["usage-lead", "usage-worker"]
        lead = synthetic_usage(usage_id="usage-lead")
        lead.update({
            "scope": "agent",
            "agent": {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"},
            "fresh_input_tokens": 600, "output_tokens": 100,
            "cache_read_tokens": 100, "cache_write_tokens": 100,
        })
        worker = synthetic_usage(usage_id="usage-worker")
        worker.update({
            "scope": "agent",
            "agent": {"agent_id": "worker-a", "role": "builder", "classification": "subagent"},
            "fresh_input_tokens": 400, "output_tokens": 100,
            "cache_read_tokens": 200, "cache_write_tokens": 300,
        })
        agent_only = aggregate_arm([run], [lead, worker])
        self.assertTrue(agent_only["usage_complete"])
        self.assertEqual(agent_only["token_totals"]["total_tokens"], 1900)

        run["usage_ids"].append("usage-run-a")
        reconciled = aggregate_arm([run], [synthetic_usage(), lead, worker])
        self.assertTrue(reconciled["usage_complete"])
        self.assertEqual(reconciled["token_totals"]["total_tokens"], 1900)

    def test_run_agent_usage_mismatch_is_rejected(self):
        run = synthetic_run()
        run["agents"] = [
            {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"},
        ]
        run["usage_ids"] = ["usage-run-a", "usage-lead"]
        agent = synthetic_usage(usage_id="usage-lead")
        agent.update({
            "scope": "agent",
            "agent": {"agent_id": "lead-a", "role": "team-lead", "classification": "lead"},
            "fresh_input_tokens": 1000000, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
        })
        with self.assertRaises(SchemaError) as caught:
            aggregate_arm([run], [synthetic_usage(), agent])
        self.assertEqual(str(caught.exception), "RUN_AGENT_USAGE_MISMATCH")

    def test_cost_division_preserves_hundred_digit_exact_cost(self):
        price = "9" * 100
        usage = synthetic_usage()
        usage.update({
            "fresh_input_tokens": 1000000, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
        })
        usage["pricing"].update({
            "fresh_input_per_million": price, "output_per_million": "0",
            "cache_read_per_million": "0", "cache_write_per_million": "0",
        })
        result = aggregate_arm([synthetic_run()], [usage])
        self.assertEqual(result["total_cost"], price)
        self.assertEqual(result["cost_per_accepted"], price)

    def test_nonterminating_cost_ratio_is_explicitly_labeled_rounded(self):
        runs = [synthetic_run("run-%d" % index) for index in range(3)]
        usage = []
        for index, run in enumerate(runs):
            record = synthetic_usage(run["run_id"])
            record.update({
                "fresh_input_tokens": 1 if index == 0 else 0, "output_tokens": 0,
                "cache_read_tokens": 0, "cache_write_tokens": 0,
            })
            record["pricing"].update({
                "fresh_input_per_million": "1", "output_per_million": "0",
                "cache_read_per_million": "0", "cache_write_per_million": "0",
            })
            usage.append(record)
        result = aggregate_arm(runs, usage)
        self.assertEqual(result["accepted_count"], 3)
        self.assertEqual(result["total_cost"], "0.000001")
        self.assertTrue(result["cost_per_accepted"].startswith("0.000000333333"))
        self.assertEqual(result["fact_labels"]["cost_per_accepted"], "DERIVED_ROUNDED")
        self.assertEqual(result["fact_labels"]["tokens_per_accepted"], "DERIVED_ROUNDED")

    def test_retry_rework_task_class_phase_invocations_and_accepted_cost(self):
        run = synthetic_run()
        run["retries"] = 1
        run["usage_ids"] = ["initial", "retry"]
        initial = synthetic_usage(usage_id="initial")
        retry = synthetic_usage(usage_id="retry")
        retry["retry_id"] = "synthetic-retry"
        retry["attempt"] = 2
        retry["workflow_phase"] = "rework"
        retry["invocation_id"] = "synthetic-rework-invocation"
        result = aggregate_arm([run], [initial, retry])
        self.assertEqual(result["token_totals"]["total_tokens"], 3800)
        self.assertEqual(result["retry_usage"]["retry_tokens"], 1900)
        self.assertEqual(result["retry_usage"]["rework_tokens"], 1900)
        self.assertEqual(result["by_task_class"]["synthetic-class"]["token_totals"]["total_tokens"], 3800)
        self.assertEqual(result["by_workflow_phase"]["implementation"]["total_tokens"], 1900)
        self.assertEqual(result["by_workflow_phase"]["rework"]["total_tokens"], 1900)
        self.assertEqual(result["invocation_counts"]["total"], 2)
        self.assertEqual(result["accepted_vs_rejected"]["accepted"]["total_tokens"], 3800)

    def test_duplicate_ids_cross_run_usage_and_incompatible_pricing_rejected(self):
        with self.assertRaises(SchemaError):
            aggregate_arm([synthetic_run(), synthetic_run()], [synthetic_usage()])
        with self.assertRaises(SchemaError):
            aggregate_arm([synthetic_run()], [synthetic_usage(), synthetic_usage()])
        with self.assertRaises(SchemaError):
            aggregate_arm([synthetic_run()], [synthetic_usage(run_id="other-run")])
        first = synthetic_usage()
        second = synthetic_usage(usage_id="usage-second")
        second["pricing"]["cache_read_per_million"] = "9.99"
        run = synthetic_run()
        run["usage_ids"] = ["usage-run-a", "usage-second"]
        with self.assertRaises(SchemaError):
            aggregate_arm([run], [first, second])

    def test_run_budget_covers_all_six_dimensions_and_failures(self):
        run = synthetic_run(outcome="failed")
        run["retries"] = 2
        run["human_interventions"] = 3
        result = aggregate_arm([run], [synthetic_usage()])
        limits = {
            "total_tokens": 1900,
            "cost": "0.008355",
            "wall_time_ms": 1000,
            "human_interventions": 3,
            "retries": 2,
            "failures": 1,
        }
        self.assertEqual(check_run_budget(result, limits)["status"], "PASS")
        limits["total_tokens"] = 1899
        self.assertEqual(check_run_budget(result, limits)["exceeded"], ["total_tokens"])
        limits = dict(limits, total_tokens=1900, failures=0)
        self.assertEqual(check_run_budget(result, limits)["exceeded"], ["failures"])


if __name__ == "__main__":
    unittest.main()
