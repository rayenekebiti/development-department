import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from optimize.manifests import (
    canonical_json,
    consume_holdout,
    freeze_manifest,
    validate_controlled_compare,
    validate_splits,
)
from optimize.schemas import SchemaError
from optimize.tests.test_schemas import synthetic_run


def role(model="model-a", effort="high"):
    return {
        "model_id": model,
        "effort": effort,
        "max_turns": 8,
        "min_turns": 2,
        "skills": [{"skill_id": "skill-a", "version": "1", "sha256": "a" * 64, "required": True}],
        "tools": [{"tool_id": "tool-a", "version": "1", "sha256": "b" * 64}],
        "required_skills": ["skill-a"],
        "required_tools": ["tool-a"],
        "allowed_models": [model],
        "allowed_efforts": ["medium", "high"],
        "model_floor": model,
        "effort_floor": effort,
        "verbosity_floor": "standard",
        "agent_sha256": "c" * 64,
        "settings_sha256": "d" * 64,
    }


def synthetic_manifest():
    return {
        "schema": "offline-efficiency-manifest/v1",
        "experiment_id": "synthetic-experiment",
        "config_version": "synthetic-config-v1",
        "base_commit": "e" * 40,
        "agent_sha256": "f" * 64,
        "settings_sha256": "1" * 64,
        "agents": {
            "team-lead": role(),
            "auth-payments": role(),
            "code-reviewer": role(),
            "security-reviewer": role(),
            "verification": role(),
            "finalization": role(),
            "worker": role(),
        },
        "routing": {
            "version": "1", "sha256": "2" * 64,
            "policies": {"routing-a": {"version": "1", "sha256": "3" * 64, "protected": False}},
        },
        "skills": {"skill-a": {"version": "1", "sha256": "a" * 64}},
        "tools": {"tool-a": {"version": "1", "sha256": "b" * 64}},
        "verification": {"version": "verification/v1", "runner_sha256": "4" * 64},
        "dataset": {
            "version": "synthetic-dataset-v1", "sha256": "5" * 64,
            "split_version": "1", "split_sha256": "6" * 64,
            "task_version": "1", "task_sha256": "7" * 64,
            "equivalence_version": "1", "equivalence_sha256": "8" * 64,
            "evaluator_sha256": "9" * 64, "test_sha256": "a" * 64,
            "splits": {
                "analysis": {"run_ids": ["run-a"], "task_ids": ["task-a"]},
                "development": {"run_ids": ["run-d"], "task_ids": ["task-d"]},
                "holdout": {"run_ids": ["run-h"], "task_ids": ["task-h"]},
            },
        },
        "token_accounting": {
            "schema_version": "offline-token-usage/v1",
            "accounting_version": "1",
            "pricing_version": "synthetic-pricing-v1",
            "currency": "USD",
            "prices": {
                "fresh_input_per_million": "3.50",
                "output_per_million": "15.00",
                "cache_read_per_million": "0.35",
                "cache_write_per_million": "4.375",
            },
        },
        "campaign_budgets": {
            "analyzer_calls": 10, "experiments": 1, "parallel_runs": 1,
            "retries": 2, "wall_seconds": 100, "estimated_cost_micros": 1000,
        },
        "run_budgets": {
            "total_tokens": 10000, "cost": "1.00", "wall_time_ms": 10000,
            "human_interventions": 2, "retries": 2, "failures": 1,
        },
        "thresholds": {
            "min_tasks": 1, "min_repeats": 1, "min_accepted_observations": 1,
            "efficiency_threshold": "0.10", "quality_threshold": "1.00",
            "completeness_threshold": "1.00", "reliability_threshold": "1.00",
        },
        "gate_policy": {
            "safety": "REQUIRED", "verification": "REQUIRED", "ci": "REQUIRED",
            "quality": "REQUIRED", "completeness": "REQUIRED", "reliability": "REQUIRED",
            "efficiency": "REQUIRED",
        },
        "execution": {
            "sandbox": "offline-only", "permissions": ["read_analysis", "read_development"],
            "network": False, "session": "isolated", "worktree": "ephemeral",
            "timeout_seconds": 100, "parallelism": 1,
            "ci": {"required": True, "version": "1", "sha256": "b" * 64},
        },
        "candidate": {
            "intervention": {"class": "conditional_invocation", "parameters": {
                "condition_id": "condition-a", "enabled": False,
            }},
            "validation_status": "UNVALIDATED",
        },
    }


class ManifestFreezeTests(unittest.TestCase):
    def test_canonical_json_sha256_and_exclusive_write(self):
        value = synthetic_manifest()
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "manifest.json"
            frozen = freeze_manifest(value, destination)
            raw = destination.read_bytes()
            self.assertEqual(raw, canonical_json(frozen))
            self.assertEqual(hashlib.sha256(canonical_json({k: v for k, v in frozen.items() if k != "manifest_sha256"})).hexdigest(), frozen["manifest_sha256"])
            self.assertEqual(len(frozen["candidate"]["sha256"]), 64)
            self.assertEqual(frozen["candidate"]["validation_status"], "UNVALIDATED")
            with self.assertRaises(SchemaError):
                freeze_manifest(value, destination)
            self.assertEqual(destination.read_bytes(), raw)

    def test_complete_campaign_dimensions_and_required_controls(self):
        value = synthetic_manifest()
        del value["campaign_budgets"]["estimated_cost_micros"]
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SchemaError):
                freeze_manifest(value, Path(directory) / "manifest.json")
        for key in ("tools", "verification", "dataset", "token_accounting", "execution", "thresholds", "base_commit"):
            value = synthetic_manifest()
            del value[key]
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(SchemaError):
                    freeze_manifest(value, Path(directory) / "manifest.json")

    def test_candidate_tamper_and_unknown_fields_rejected(self):
        value = synthetic_manifest()
        value["candidate"]["sha256"] = "0" * 64
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SchemaError):
                freeze_manifest(value, Path(directory) / "manifest.json")
        value = synthetic_manifest()
        value["uncontrolled"] = True
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SchemaError):
                freeze_manifest(value, Path(directory) / "manifest.json")

    def test_symlink_and_traversal_destinations_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target"
            target.write_text("do not overwrite", encoding="utf-8")
            link = root / "manifest.json"
            link.symlink_to(target)
            with self.assertRaises(SchemaError):
                freeze_manifest(synthetic_manifest(), link)
            self.assertEqual(target.read_text(encoding="utf-8"), "do not overwrite")
            with self.assertRaises(SchemaError):
                freeze_manifest(synthetic_manifest(), root / ".." / "manifest.json")
            real = root / "real"
            real.mkdir()
            parent_link = root / "linked"
            parent_link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(SchemaError):
                freeze_manifest(synthetic_manifest(), parent_link / "manifest.json")


class SplitTests(unittest.TestCase):
    def test_disjoint_repeated_runs_and_holdout_non_access(self):
        records = []
        for split, prefix in (("analysis", "a"), ("development", "d"), ("holdout", "h")):
            for index in range(2):
                run = synthetic_run("%s-run-%d" % (prefix, index))
                run["split"] = split
                run["task_id"] = prefix + "-task"
                records.append(run)
        result = validate_splits(records)
        self.assertEqual(result["analysis"]["task_ids"], ["a-task"])
        self.assertEqual(len(result["analysis"]["run_ids"]), 2)
        self.assertEqual(result["candidate_access"], ["analysis", "development"])
        self.assertEqual(result["holdout_access"], "BLOCKED_UNTIL_CONSUMPTION")

    def test_cross_split_run_task_and_duplicate_run_rejected(self):
        first = synthetic_run("run-a")
        first["task_id"] = "shared-task"
        second = synthetic_run("run-d")
        second.update(split="development", task_id="shared-task")
        with self.assertRaises(SchemaError):
            validate_splits([first, second])
        second = synthetic_run("run-a")
        second["split"] = "development"
        with self.assertRaises(SchemaError):
            validate_splits([synthetic_run("run-a"), second])
        second = synthetic_run("run-d")
        second.update(split="holdout", run_id="run-a")
        with self.assertRaises(SchemaError):
            validate_splits([synthetic_run("run-a"), second])


class HoldoutTests(unittest.TestCase):
    def test_single_consumption_binds_all_three_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "holdout.json"
            entry = consume_holdout(ledger, "synthetic-experiment", "a" * 64, "b" * 64)
            self.assertEqual(entry["status"], "CONSUMED")
            self.assertEqual(entry["candidate_hash"], "a" * 64)
            self.assertEqual(entry["manifest_hash"], "b" * 64)
            for experiment in ("synthetic-experiment", "other-experiment"):
                with self.subTest(experiment=experiment), self.assertRaises(SchemaError):
                    consume_holdout(ledger, experiment, "c" * 64, "d" * 64)

    def test_early_unfrozen_or_malformed_consumption_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "holdout.json"
            for args in (("experiment", "", "b" * 64), ("experiment", "a" * 64, None), ("experiment", "a" * 64, "b" * 64)):
                if args[1] and args[2]:
                    continue
                with self.subTest(args=args), self.assertRaises(SchemaError):
                    consume_holdout(ledger, *args)
            ledger.write_text("not json", encoding="utf-8")
            with self.assertRaises(SchemaError):
                consume_holdout(ledger, "experiment", "a" * 64, "b" * 64)


class ControlledCompareTests(unittest.TestCase):
    def test_arm_run_timestamps_and_declared_intervention_delta_allowed(self):
        control = synthetic_manifest()
        candidate = copy.deepcopy(control)
        candidate.update(arm="candidate", run_ids=["run-c"], started_at="2026-01-01T00:00:00Z")
        control.update(arm="control", run_ids=["run-a"], started_at="2025-01-01T00:00:00Z")
        candidate["agents"]["worker"]["model_id"] = "model-b"
        declared = {"class": "model_selection", "parameters": {"role": "worker", "model_id": "model-b"}}
        candidate["candidate"]["intervention"] = declared
        result = validate_controlled_compare(control, candidate, declared)
        self.assertTrue(result["valid"])

    def test_every_uncontrolled_control_difference_invalid(self):
        mutations = [
            ("base_commit", lambda value: value.update(base_commit="0" * 40)),
            ("tools", lambda value: value["tools"]["tool-a"].update(version="2")),
            ("evaluator", lambda value: value["dataset"].update(evaluator_sha256="0" * 64)),
            ("tests", lambda value: value["dataset"].update(test_sha256="0" * 64)),
            ("ci", lambda value: value["execution"]["ci"].update(version="2")),
            ("thresholds", lambda value: value["thresholds"].update(min_tasks=2)),
            ("token", lambda value: value["token_accounting"].update(pricing_version="other")),
            ("settings", lambda value: value.update(settings_sha256="0" * 64)),
            ("tasks", lambda value: value["dataset"]["splits"]["analysis"].update(task_ids=["other-task"])),
            ("candidate_class", lambda value: value["candidate"].update(intervention={
                "class": "verbosity", "parameters": {"role": "worker", "level": "concise"}
            })),
            ("candidate_metadata", lambda value: value["candidate"].update(observation="UNDECLARED_CHANGE")),
        ]
        for name, mutate in mutations:
            control = synthetic_manifest()
            candidate = copy.deepcopy(control)
            mutate(candidate)
            with self.subTest(name=name), self.assertRaises(SchemaError):
                validate_controlled_compare(control, candidate, control["candidate"]["intervention"])


if __name__ == "__main__":
    unittest.main()
