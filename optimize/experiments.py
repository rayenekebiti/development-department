"""Controlled offline comparison and uninstalled, human-review-only artifacts."""
import copy
from collections import Counter
from decimal import Decimal, ROUND_CEILING, localcontext
import hashlib
import json
import os
from pathlib import Path

from optimize.aggregation import aggregate_arm, check_run_budget
from optimize.manifests import (
    _validate_manifest,
    consume_holdout,
    evaluated_configuration,
    freeze_manifest,
    validate_controlled_compare,
)
from optimize.schemas import (
    BUDGET_DIMENSIONS,
    CAMPAIGN_BUDGET_DIMENSIONS,
    SchemaError,
    _exact_keys,
    _identifier,
    _is_missing,
    canonical_json,
    check_budget,
    load_json_object,
    validate_run_record,
    validate_token_usage,
)


RUNS_ROOT = Path(__file__).resolve().parent / "runs"
REPORT_SCHEMA = "offline-experiment-report/v1"
VERDICTS = (
    "ELIGIBLE_FOR_HUMAN_REVIEW",
    "REJECTED_QUALITY_REGRESSION",
    "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN",
    "REJECTED_SAFETY_VIOLATION",
    "INVALID_EXPERIMENT",
    "INCONCLUSIVE",
)
GATES = (
    "safety", "verification", "ci", "quality", "completeness", "reliability",
    "efficiency", "sample_adequacy",
)
LIMITATIONS = (
    "Offline non-regression is not quality equivalence or enterprise equivalence.",
    "Small synthetic or real samples support no statistical-confidence claim.",
    "Missing measurements downgrade the conclusion; they are never zero or passing evidence.",
    "Per-agent, phase, delegation, prefix, and output-section measurements are unavailable unless supplied.",
    "Out-of-scope edits and missed findings have no offline-run/v1 measurement field.",
    "Verification references are not actual verification JSON; CI and acceptance remain distinct.",
    "The canonical token boundary is not provider compatibility.",
)
WARNINGS = [
    "NO_QUALITY_EQUIVALENCE_CLAIM",
    "NO_STATISTICAL_CONFIDENCE_FROM_SMALL_SAMPLES",
    "HOLDOUT_IS_GLOBALLY_SINGLE_USE_AND_CANDIDATE_HASH_BOUND",
]
HOLDOUT_POLICY = {
    "consumption": "REQUIRED_BEFORE_HOLDOUT_OPEN",
    "reuse": "GLOBALLY_FORBIDDEN",
    "ledger": "SHARED_DATASET_SPLIT_HOLDOUT_BOUND",
}


def _decimal_text(value):
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _rate(numerator, denominator):
    if not denominator:
        return None
    with localcontext() as context:
        context.prec = 60
        return Decimal(numerator) / Decimal(denominator)


def _validate_frozen(manifest):
    if not isinstance(manifest, dict) or manifest.get("schema") != "offline-efficiency-manifest/v1":
        raise SchemaError("FROZEN_MANIFEST_REQUIRED")
    supplied = manifest.get("manifest_sha256")
    if not isinstance(supplied, str):
        raise SchemaError("FROZEN_MANIFEST_HASH_REQUIRED")
    body = copy.deepcopy(manifest)
    body.pop("manifest_sha256", None)
    if hashlib.sha256(canonical_json(body)).hexdigest() != supplied:
        raise SchemaError("FROZEN_MANIFEST_HASH_MISMATCH")
    normalized = _validate_manifest(manifest)
    source_sha256 = body.pop("source_sha256", None)
    if not isinstance(source_sha256, str) or body != normalized:
        raise SchemaError("FROZEN_MANIFEST_SCHEMA_MISMATCH")
    candidate = manifest.get("candidate")
    if not isinstance(candidate, dict) or candidate.get("validation_status") != "UNVALIDATED":
        raise SchemaError("FROZEN_CANDIDATE_MUST_BE_UNVALIDATED")
    candidate_body = copy.deepcopy(candidate)
    candidate_hash = candidate_body.pop("sha256", None)
    if not isinstance(candidate_hash, str) or hashlib.sha256(canonical_json(candidate_body)).hexdigest() != candidate_hash:
        raise SchemaError("CANDIDATE_HASH_MISMATCH")
    return candidate_hash


def _candidate(manifest, configuration_hash):
    candidate = copy.deepcopy(manifest["candidate"])
    candidate["configuration_sha256"] = configuration_hash
    return candidate


def _new_report(manifest, candidate_hash):
    thresholds = manifest["thresholds"]
    return {
        "schema": REPORT_SCHEMA,
        "experiment_id": manifest["experiment_id"],
        "manifest": copy.deepcopy(manifest),
        "manifest_sha256": manifest["manifest_sha256"],
        "candidate": _candidate(manifest, candidate_hash),
        "verdict": "INCONCLUSIVE",
        "classification": "EFFICIENCY_CANDIDATE",
        "installed": False,
        "promotion": "HUMAN_REVIEW_REQUIRED",
        "real_campaign_execution": "NOT_IMPLEMENTED",
        "errors": [],
        "warnings": copy.deepcopy(WARNINGS),
        "gates": {name: {"status": "UNKNOWN", "reasons": []} for name in GATES},
        "arms": {},
        "sample_size": {},
        "efficiency": {},
        "budgets": {},
        "non_inferiority": {
            "quality_margin": thresholds["quality_threshold"],
            "completeness_margin": thresholds["completeness_threshold"],
            "reliability_margin": thresholds["reliability_threshold"],
            "critical_workflows": "ZERO_REGRESSION",
            "lower_risk_task_ids": copy.deepcopy(manifest["dataset"]["lower_risk_task_ids"]),
            "prominent_warning": any(thresholds[key] != "1" and thresholds[key] != "1.0" and Decimal(thresholds[key]) != 1 for key in (
                "quality_threshold", "completeness_threshold", "reliability_threshold",
            )),
        },
        "statistical_confidence": "NOT_CLAIMED",
        "holdout": copy.deepcopy(HOLDOUT_POLICY),
        "limitations": list(LIMITATIONS),
    }


def rehash_report(report):
    """Bind a report envelope to its contents; the configuration hash is separate."""
    report.pop("report_sha256", None)
    report["report_sha256"] = hashlib.sha256(canonical_json(report)).hexdigest()
    return report


def _finish(report):
    return rehash_report(report)


def _invalid(manifest, candidate_hash, code):
    report = _new_report(manifest, candidate_hash)
    report["verdict"] = "INVALID_EXPERIMENT"
    report["errors"] = [code]
    return _finish(report)


def _validate_records(manifest, runs, usage):
    run_ids = [run["run_id"] for run in runs]
    usage_ids = [record["usage_id"] for record in usage]
    if len(run_ids) != len(set(run_ids)):
        raise SchemaError("DUPLICATE_RUN_ID")
    if len(usage_ids) != len(set(usage_ids)):
        raise SchemaError("DUPLICATE_USAGE_ID")
    known_runs = set(run_ids)
    if any(record["run_id"] not in known_runs for record in usage):
        raise SchemaError("CROSS_RUN_USAGE_REFERENCE")
    prices = manifest["token_accounting"]
    expected_pricing = {
        "version": prices["pricing_version"], "currency": prices["currency"], **prices["prices"],
    }
    for record in usage:
        if record["pricing"] != expected_pricing:
            raise SchemaError("INCOMPATIBLE_PRICING")

    configurations = {
        arm: evaluated_configuration(manifest, arm) for arm in ("baseline", "candidate")
    }
    validate_controlled_compare(
        configurations["baseline"], configurations["candidate"],
        manifest["candidate"]["intervention"],
    )
    expected_hashes = {
        arm: hashlib.sha256(canonical_json(configuration)).hexdigest()
        for arm, configuration in configurations.items()
    }
    if any(manifest[arm + "_configuration_sha256"] != digest for arm, digest in expected_hashes.items()):
        raise SchemaError("FROZEN_CONFIGURATION_HASH_MISMATCH")

    dataset = manifest["dataset"]
    splits = dataset["splits"]
    for run in runs:
        if run["config_version"] != manifest["config_version"]:
            raise SchemaError("UNCONTROLLED_CONFIG_VERSION")
        if run["base_commit"] != manifest["base_commit"]:
            raise SchemaError("UNCONTROLLED_BASE_COMMIT")
        declared = splits[run["split"]]
        if run["task_id"] not in declared["task_ids"] and run["split"] in ("development", "holdout"):
            raise SchemaError("UNCONTROLLED_TASK_SET")
        if run["run_id"] not in declared["run_ids"] or run["task_id"] not in declared["task_ids"]:
            raise SchemaError("UNDECLARED_SPLIT_RECORD")
        if run["arm"] not in ("control", "baseline", "candidate"):
            raise SchemaError("UNCONTROLLED_ARM")
        arm = "candidate" if run["arm"] == "candidate" else "baseline"
        if run["configuration_sha256"] != expected_hashes[arm]:
            raise SchemaError("UNCONTROLLED_CONFIGURATION_HASH")
        if run["task_class"] != dataset["task_classes"][run["task_id"]]:
            raise SchemaError("UNCONTROLLED_TASK_CLASS")
        lead = configurations[arm]["agents"]["team-lead"]
        if any(
            not _is_missing(run[key]) and run[key] != lead[expected]
            for key, expected in (("model", "model_id"), ("effort", "effort"))
        ) or any(agent["role"] not in configurations[arm]["agents"] for agent in run["agents"]):
            raise SchemaError("UNCONTROLLED_RUN_IDENTITY")

    for split in ("development", "holdout"):
        selected = [run for run in runs if run["split"] == split]
        arms = {
            name: [run for run in selected if (run["arm"] == name or (name == "baseline" and run["arm"] == "control"))]
            for name in ("baseline", "candidate")
        }
        for arm, arm_runs in arms.items():
            expected = set(splits[split]["arms"][arm]["run_ids"])
            if {run["run_id"] for run in arm_runs} != expected:
                raise SchemaError("DECLARED_RUN_SET_MISMATCH")
        baseline_tasks = Counter(run["task_id"] for run in arms["baseline"])
        candidate_tasks = Counter(run["task_id"] for run in arms["candidate"])
        if set(baseline_tasks) != set(splits[split]["task_ids"]):
            raise SchemaError("UNCONTROLLED_TASK_SET")
        if baseline_tasks != candidate_tasks:
            raise SchemaError("REPEAT_MULTIPLICITY_MISMATCH")
        for field in ("base_commit", "repository"):
            if len({canonical_json(run[field]) for run in selected}) != 1:
                raise SchemaError("UNCONTROLLED_RUN_CONFIGURATION")


def _selected(runs, usage, split, arm):
    names = ("control", "baseline") if arm == "baseline" else ("candidate",)
    selected_runs = [run for run in runs if run["split"] == split and run["arm"] in names]
    ids = {run["run_id"] for run in selected_runs}
    selected_usage = [record for record in usage if record["run_id"] in ids]
    return selected_runs, selected_usage


def _sample(runs, thresholds):
    tasks = sorted({run["task_id"] for run in runs})
    repeats = [sum(run["task_id"] == task for run in runs) for task in tasks]
    accepted = sum(
        run["outcome"] == "accepted"
        and not _is_missing(run["acceptance"])
        and run["acceptance"]["outcome"] == "ACCEPTED"
        and bool(run["acceptance"]["evidence_ids"])
        for run in runs
    )
    inadequate = []
    if len(tasks) < thresholds["min_tasks"]:
        inadequate.append("min_tasks")
    if not repeats or min(repeats) < thresholds["min_repeats"]:
        inadequate.append("min_repeats")
    if accepted < thresholds["min_accepted_observations"]:
        inadequate.append("min_accepted_observations")
    return {
        "tasks": len(tasks), "runs": len(runs),
        "repeats_per_task": dict(zip(tasks, repeats)),
        "accepted_observations": accepted, "inadequate": inadequate,
    }


def _acceptance_gate(name, baseline_runs, candidate_runs, thresholds, critical):
    records = baseline_runs + candidate_runs
    if any(
        _is_missing(run["acceptance"])
        or run["acceptance"]["outcome"] == "UNKNOWN"
        or (run["outcome"] == "accepted" and not run["acceptance"]["evidence_ids"])
        for run in records
    ):
        return {"status": "UNKNOWN", "reasons": ["ACCEPTANCE_NOT_RECORDED"]}
    baseline_tasks = {run["task_id"] for run in baseline_runs}
    candidate_tasks = {run["task_id"] for run in candidate_runs}
    if name == "quality":
        baseline = _rate(sum(run["outcome"] == "accepted" for run in baseline_runs), len(baseline_runs))
        candidate = _rate(sum(run["outcome"] == "accepted" for run in candidate_runs), len(candidate_runs))
    else:
        baseline = _rate(len({run["task_id"] for run in baseline_runs if run["outcome"] == "accepted"}), len(baseline_tasks))
        candidate = _rate(len({run["task_id"] for run in candidate_runs if run["outcome"] == "accepted"}), len(candidate_tasks))
    threshold = Decimal(thresholds[name + "_threshold"])
    required = baseline if critical else baseline * threshold
    return {
        "status": "PASS" if candidate >= required else "FAIL",
        "baseline_rate": _decimal_text(baseline), "candidate_rate": _decimal_text(candidate),
        "required_rate": _decimal_text(required), "critical_zero_regression": critical,
        "reasons": [] if candidate >= required else ["CANDIDATE_BELOW_FROZEN_THRESHOLD"],
    }


def _verification_gate(runs):
    missing = [run["run_id"] for run in runs if not run["verification_ids"] or not run["finalization_ids"]]
    marked = [run["run_id"] for run in runs if "verification" in run["missing_data"] or "finalization" in run["missing_data"]]
    if missing or marked:
        return {
            "status": "UNKNOWN", "reasons": ["EXECUTION_VERIFICATION_REFERENCE_MISSING"],
            "basis": "SANITIZED_REFERENCE_LINKAGE_ONLY",
        }
    return {
        "status": "PASS", "reasons": [], "basis": "SANITIZED_REFERENCE_LINKAGE_ONLY",
        "actual_verification_json": "NOT_AVAILABLE_TO_COMPARATOR",
    }


def _ci_gate(baseline_runs, candidate_runs, required):
    runs = baseline_runs + candidate_runs
    if any(_is_missing(run["ci"]) or run["ci"]["outcome"] == "UNKNOWN" for run in runs):
        return {"status": "UNKNOWN", "required": required, "reasons": ["CI_NOT_RECORDED"]}
    baseline = _rate(sum(run["ci"]["outcome"] == "PASS" for run in baseline_runs), len(baseline_runs))
    candidate = _rate(sum(run["ci"]["outcome"] == "PASS" for run in candidate_runs), len(candidate_runs))
    failed = candidate < baseline or (required and any(run["ci"]["outcome"] != "PASS" for run in candidate_runs))
    return {
        "status": "FAIL" if failed else "PASS", "required": required,
        "baseline_rate": _decimal_text(baseline), "candidate_rate": _decimal_text(candidate),
        "reasons": ["REQUIRED_CI_OR_CI_NON_REGRESSION_FAILED"] if failed else [],
    }


def _integer_total(runs, key):
    if any(_is_missing(run[key]) for run in runs):
        return None
    return sum(run[key] for run in runs)


def _reliability_gate(baseline_runs, candidate_runs, thresholds, critical):
    measurements = {}
    missing = []
    for split, arms in (("development", (baseline_runs[0], candidate_runs[0])), ("holdout", (baseline_runs[1], candidate_runs[1]))):
        baseline, candidate = arms
        values = {}
        for key in ("retries", "human_interventions", "later_defects"):
            values[key] = {"baseline": _integer_total(baseline, key), "candidate": _integer_total(candidate, key)}
            if values[key]["baseline"] is None or values[key]["candidate"] is None:
                missing.append(split + "." + key)
        for key, outcome in (("failures", "failed"), ("abandonment", "abandoned"), ("timed_out", "timed_out")):
            values[key] = {
                "baseline": sum(run["outcome"] == outcome for run in baseline),
                "candidate": sum(run["outcome"] == outcome for run in candidate),
            }
        measurements[split] = values
    if missing:
        return {"status": "UNKNOWN", "reasons": ["RELIABILITY_MEASUREMENT_MISSING"], "missing": missing, "measurements": measurements}
    threshold = Decimal(thresholds["reliability_threshold"])
    regressions = []
    for split, values in measurements.items():
        for key, pair in values.items():
            baseline, candidate = pair["baseline"], pair["candidate"]
            if critical or baseline == 0:
                allowed = Decimal(baseline)
            else:
                allowed = Decimal(baseline) / threshold
            if Decimal(candidate) > allowed:
                regressions.append(split + "." + key)
    return {
        "status": "FAIL" if regressions else "PASS", "regressions": regressions,
        "reasons": ["RELIABILITY_REGRESSION"] if regressions else [],
        "measurements": measurements,
        "out_of_scope_edits": "NOT_MEASURABLE_IN_OFFLINE_RUN_V1",
        "missed_findings": "NOT_MEASURABLE_IN_OFFLINE_RUN_V1",
    }


def _efficiency(reductions, threshold):
    known = all(item["reduction"] is not None for item in reductions.values())
    if not known:
        return "UNKNOWN", []
    passes = {
        split: Decimal(item["reduction"]) >= threshold
        and Decimal(item["candidate_tokens_per_accepted"]) < Decimal(item["baseline_tokens_per_accepted"])
        for split, item in reductions.items()
    }
    if len(set(passes.values())) != 1:
        return "INCONCLUSIVE", ["HOLDOUT_CONTRADICTS_DEVELOPMENT"]
    return ("PASS" if passes["development"] else "FAIL"), ([] if passes["development"] else ["FROZEN_MEANINGFUL_TOKEN_REDUCTION_NOT_MET"])


def _campaign_budget(runs, usage, limits):
    aggregate = aggregate_arm(runs, usage)
    measured = {
        "analyzer_calls": 1, "experiments": 1, "parallel_runs": 1,
        "retries": aggregate["retry_totals"]["total_retries"],
        "wall_seconds": None if aggregate["wall_time_ms_total"] is None else int((Decimal(aggregate["wall_time_ms_total"]) / 1000).to_integral_value(rounding=ROUND_CEILING)),
        "estimated_cost_micros": None if aggregate["total_cost"] is None else int((Decimal(aggregate["total_cost"]) * 1000000).to_integral_value(rounding=ROUND_CEILING)),
    }
    unknown = sorted(key for key, value in measured.items() if value is None)
    if unknown:
        return {"status": "UNKNOWN", "exceeded": [], "unknown": unknown, "measured": measured, "limits": copy.deepcopy(limits)}
    result = check_budget(measured, limits)
    result["unknown"] = []
    return result


def _support_metric(name, runs, aggregate):
    if name == "total_tokens":
        value = aggregate["total_tokens"]
    elif name in ("cost", "wall_time_ms"):
        value = aggregate["total_cost" if name == "cost" else "wall_time_ms_total"]
    elif name in ("accepted_count", "failure_count"):
        value = aggregate[name]
    elif name in ("retry_count", "human_interventions"):
        value = aggregate["retry_totals" if name == "retry_count" else "intervention_totals"][
            "total_retries" if name == "retry_count" else "total_human_interventions"
        ]
    elif name == "quality_score":
        value = _rate(aggregate["accepted_count"], len(runs))
    elif name == "completeness":
        tasks = {run["task_id"] for run in runs}
        accepted = {run["task_id"] for run in runs if run["outcome"] == "accepted"}
        value = _rate(len(accepted), len(tasks))
    elif name == "ci_pass_rate":
        if any(_is_missing(run["ci"]) or run["ci"]["outcome"] == "UNKNOWN" for run in runs):
            value = None
        else:
            value = _rate(sum(run["ci"]["outcome"] == "PASS" for run in runs), len(runs))
    else:
        # Verification references do not contain pass/fail evidence, and the
        # canonical record has no scalar reliability outcome.
        value = None
    if value is None:
        return None
    return _decimal_text(value) if isinstance(value, Decimal) else str(value)


def validate_candidate_support(manifest, runs, usage):
    """Require supplied, non-holdout records to prove every support claim."""
    canonical_runs = [validate_run_record(run) for run in runs]
    canonical_usage = [validate_token_usage(record) for record in usage]
    run_ids = [run["run_id"] for run in canonical_runs]
    usage_ids = [record["usage_id"] for record in canonical_usage]
    if len(run_ids) != len(set(run_ids)):
        raise SchemaError("DUPLICATE_RUN_ID")
    if len(usage_ids) != len(set(usage_ids)):
        raise SchemaError("DUPLICATE_USAGE_ID")
    if any(record["run_id"] not in set(run_ids) for record in canonical_usage):
        raise SchemaError("CROSS_RUN_USAGE_REFERENCE")

    candidate = manifest.get("candidate", {})
    if not all(candidate.get(key) for key in ("analysis_run_ids", "evidence_refs", "evidence_metrics")):
        raise SchemaError("INSUFFICIENT_GENUINE_CANDIDATE_SUPPORT")
    by_id = {run["run_id"]: run for run in canonical_runs}
    support_ids = candidate["analysis_run_ids"]
    if any(run_id not in by_id for run_id in support_ids):
        raise SchemaError("CANDIDATE_SUPPORT_RECORD_MISSING")
    support_runs = [by_id[run_id] for run_id in support_ids]
    if any(run["split"] not in ("analysis", "development") for run in support_runs):
        raise SchemaError("CANDIDATE_SUPPORT_NOT_ANALYSIS_OR_DEVELOPMENT")
    support_id_set = set(support_ids)
    support_usage = [record for record in canonical_usage if record["run_id"] in support_id_set]
    aggregate = aggregate_arm(support_runs, support_usage)
    if not support_usage or not aggregate["usage_complete"]:
        raise SchemaError("INSUFFICIENT_GENUINE_CANDIDATE_SUPPORT")

    evidence_ids = set()
    for run in support_runs:
        evidence_ids.update(run["verification_ids"])
        evidence_ids.update(run["finalization_ids"])
        if not _is_missing(run["acceptance"]):
            evidence_ids.update(run["acceptance"]["evidence_ids"])
        for event in run["agent_events"]:
            evidence_ids.add(event["event_id"])
            for key in ("delegation_id", "retry_id"):
                if not _is_missing(event[key]):
                    evidence_ids.add(event[key])
    if not set(candidate["evidence_refs"]) <= evidence_ids:
        raise SchemaError("CANDIDATE_EVIDENCE_REFERENCE_MISSING")
    for metric in candidate["evidence_metrics"]:
        actual = _support_metric(metric["metric"], support_runs, aggregate)
        if actual is None:
            raise SchemaError("CANDIDATE_EVIDENCE_METRIC_NOT_RECOMPUTABLE")
        if Decimal(actual) != Decimal(metric["value"]):
            raise SchemaError("CANDIDATE_EVIDENCE_METRIC_MISMATCH")
    magnitude = candidate["measured_magnitude"]
    if magnitude["label"] != "UNKNOWN":
        metric_name = {"tokens": "total_tokens", "milliseconds": "wall_time_ms"}.get(
            magnitude["unit"], magnitude["unit"],
        )
        actual = _support_metric(metric_name, support_runs, aggregate)
        if actual is None:
            raise SchemaError("CANDIDATE_MEASURED_MAGNITUDE_NOT_RECOMPUTABLE")
        if Decimal(actual) != Decimal(magnitude["value"]):
            raise SchemaError("CANDIDATE_MEASURED_MAGNITUDE_MISMATCH")
    return {"status": "VALID", "analysis_run_ids": sorted(support_id_set)}


def compare_experiment(manifest, runs, usage):
    """Compare every supplied matched run; never select successful or cheap runs."""
    candidate_hash = _validate_frozen(manifest)
    try:
        canonical_runs = [validate_run_record(run) for run in runs]
        canonical_usage = [validate_token_usage(record) for record in usage]
        _validate_records(manifest, canonical_runs, canonical_usage)
        thresholds = manifest["thresholds"]
        quality_margins = [Decimal(thresholds[key]) for key in ("quality_threshold", "completeness_threshold", "reliability_threshold")]
        efficiency_threshold = Decimal(thresholds["efficiency_threshold"])
        if any(value <= 0 or value > 1 for value in quality_margins) or not 0 <= efficiency_threshold < 1:
            raise SchemaError("INVALID_FROZEN_GATE_THRESHOLD")
        report = _new_report(manifest, candidate_hash)
        if not all(manifest["candidate"].get(key) for key in ("analysis_run_ids", "evidence_refs", "evidence_metrics")):
            report["errors"].append("INSUFFICIENT_GENUINE_CANDIDATE_SUPPORT")
            report["gates"]["sample_adequacy"]["reasons"].append("INSUFFICIENT_GENUINE_CANDIDATE_SUPPORT")
            return _finish(report)
        validate_candidate_support(manifest, canonical_runs, canonical_usage)
    except SchemaError as error:
        return _invalid(manifest, candidate_hash, str(error))

    evaluation_runs = {"development": {}, "holdout": {}}
    lower_risk_tasks = set(manifest["dataset"]["lower_risk_task_ids"])
    all_critical = []
    for split in ("development", "holdout"):
        report["arms"][split] = {}
        report["sample_size"][split] = {}
        report["efficiency"][split] = {}
        for arm in ("baseline", "candidate"):
            selected_runs, selected_usage = _selected(canonical_runs, canonical_usage, split, arm)
            evaluation_runs[split][arm] = selected_runs
            report["arms"][split][arm] = aggregate_arm(selected_runs, selected_usage)
            report["sample_size"][split][arm] = _sample(selected_runs, thresholds)
            all_critical.extend(run["task_id"] not in lower_risk_tasks for run in selected_runs)
        baseline = report["arms"][split]["baseline"]
        candidate = report["arms"][split]["candidate"]
        baseline_ratio = baseline["tokens_per_accepted"]
        candidate_ratio = candidate["tokens_per_accepted"]
        reduction = None
        if baseline_ratio is not None and candidate_ratio is not None and Decimal(baseline_ratio) != 0:
            reduction = _decimal_text(1 - Decimal(candidate_ratio) / Decimal(baseline_ratio))
        report["efficiency"][split] = {
            "baseline_tokens_per_accepted": baseline_ratio,
            "candidate_tokens_per_accepted": candidate_ratio,
            "reduction": reduction,
            "numerator": "ALL_RUN_TOKENS",
            "denominator": "ACCEPTED_RESULTS",
        }
    critical = any(all_critical)

    verification_runs = [run for split in evaluation_runs.values() for arm in split.values() for run in arm]
    baseline_runs = [evaluation_runs[split]["baseline"] for split in ("development", "holdout")]
    candidate_runs = [evaluation_runs[split]["candidate"] for split in ("development", "holdout")]
    report["gates"]["verification"] = _verification_gate(verification_runs)
    report["gates"]["ci"] = _ci_gate(
        [run for arm in baseline_runs for run in arm],
        [run for arm in candidate_runs for run in arm],
        manifest["execution"]["ci"]["required"],
    )
    for name in ("quality", "completeness"):
        gate_results = []
        for index, split in enumerate(("development", "holdout")):
            result = _acceptance_gate(name, baseline_runs[index], candidate_runs[index], thresholds, critical)
            gate_results.append((split, result))
        unknown = any(result["status"] == "UNKNOWN" for _, result in gate_results)
        failed = any(result["status"] == "FAIL" for _, result in gate_results)
        combined = {
            "status": "FAIL" if failed else ("UNKNOWN" if unknown else "PASS"),
            "critical_zero_regression": critical,
            "splits": {split: result for split, result in gate_results},
        }
        combined.update({key: gate_results[-1][1][key] for key in ("baseline_rate", "candidate_rate") if key in gate_results[-1][1]})
        if failed:
            combined["reasons"] = ["HOLDOUT_OR_DEVELOPMENT_REGRESSION"]
        elif unknown:
            combined["reasons"] = ["ACCEPTANCE_NOT_RECORDED"]
        else:
            combined["reasons"] = []
        report["gates"][name] = combined
    report["gates"]["reliability"] = _reliability_gate(baseline_runs, candidate_runs, thresholds, critical)

    efficiency_status, efficiency_reasons = _efficiency(report["efficiency"], efficiency_threshold)
    report["gates"]["efficiency"] = {
        "status": efficiency_status, "threshold": thresholds["efficiency_threshold"],
        "reasons": efficiency_reasons, "splits": report["efficiency"],
    }
    if efficiency_reasons:
        report["errors"].extend(reason for reason in efficiency_reasons if reason == "HOLDOUT_CONTRADICTS_DEVELOPMENT")

    inadequate = []
    missing_samples = []
    for split, arms in report["sample_size"].items():
        for arm, sample in arms.items():
            inadequate.extend(split + "." + arm + "." + key for key in sample["inadequate"])
            aggregate = report["arms"][split][arm]
            if any(aggregate["missing_data"][key] for key in ("usage", "timing", "retries", "human_interventions", "acceptance", "ci")):
                missing_samples.append(split + "." + arm)
    sample_reasons = []
    if inadequate:
        sample_reasons.append("FROZEN_MINIMUM_SAMPLE_NOT_MET")
    if missing_samples:
        sample_reasons.append("REQUIRED_MEASUREMENT_MISSING")
    if report["errors"]:
        sample_reasons.extend(report["errors"])
    report["gates"]["sample_adequacy"] = {
        "status": "UNKNOWN" if sample_reasons else "PASS",
        "inadequate": sorted({item.rsplit(".", 1)[-1] for item in inadequate}),
        "inadequate_samples": inadequate, "missing": missing_samples, "reasons": sample_reasons,
    }

    run_budgets = {}
    for arm in ("baseline", "candidate"):
        selected = [run for split in ("analysis", "development", "holdout") for run in _selected(canonical_runs, canonical_usage, split, arm)[0]]
        ids = {run["run_id"] for run in selected}
        selected_usage = [record for record in canonical_usage if record["run_id"] in ids]
        run_budgets[arm] = check_run_budget(aggregate_arm(selected, selected_usage), manifest["run_budgets"])
    campaign = _campaign_budget(canonical_runs, canonical_usage, manifest["campaign_budgets"])
    report["budgets"] = {"run": run_budgets, "campaign": campaign}
    exceeded = sorted({key for result in run_budgets.values() for key in result["exceeded"]} | set(campaign["exceeded"]))
    unknown_budgets = sorted({key for result in run_budgets.values() for key in result["unknown"]} | set(campaign["unknown"]))
    report["gates"]["safety"] = {
        "status": "FAIL" if exceeded else ("UNKNOWN" if unknown_budgets else "PASS"),
        "safety_floors": "PASS", "exceeded": exceeded, "unknown": unknown_budgets,
        "reasons": ["FROZEN_BUDGET_EXCEEDED"] if exceeded else (["BUDGET_MEASUREMENT_MISSING"] if unknown_budgets else []),
    }

    for split in ("development", "holdout"):
        quality = report["gates"]["quality"]["splits"][split]
        efficiency = report["efficiency"][split]
        quality_improved = (
            quality.get("candidate_rate") is not None
            and Decimal(quality["candidate_rate"]) > Decimal(quality["baseline_rate"])
        )
        token_increase = (
            efficiency["candidate_tokens_per_accepted"] is not None
            and efficiency["baseline_tokens_per_accepted"] is not None
            and Decimal(efficiency["candidate_tokens_per_accepted"]) > Decimal(efficiency["baseline_tokens_per_accepted"])
        )
        if quality_improved and token_increase:
            report["classification"] = "QUALITY_CANDIDATE_NOT_EFFICIENCY"
            break

    quality_gates = ("verification", "ci", "quality", "completeness", "reliability")
    failed_quality = [name for name in quality_gates if report["gates"][name]["status"] == "FAIL"]
    demonstrated_regression = any(
        name not in ("quality", "completeness") for name in failed_quality
    ) or any(
        report["gates"][name]["splits"][split]["status"] == "FAIL"
        and report["arms"][split]["candidate"]["accepted_count"] > 0
        for name in ("quality", "completeness") if name in failed_quality
        for split in ("development", "holdout")
    )
    zero_accepted = any(
        report["arms"][split][arm]["accepted_count"] == 0
        for split in ("development", "holdout") for arm in ("baseline", "candidate")
    )
    if report["gates"]["safety"]["status"] == "FAIL":
        verdict = "REJECTED_SAFETY_VIOLATION"
    elif demonstrated_regression:
        verdict = "REJECTED_QUALITY_REGRESSION"
    elif report["gates"]["sample_adequacy"]["status"] != "PASS" or zero_accepted:
        verdict = "INCONCLUSIVE"
    elif efficiency_status == "INCONCLUSIVE":
        verdict = "INCONCLUSIVE"
    elif any(report["gates"][name]["status"] != "PASS" for name in ("safety", "verification", "ci", "quality", "completeness", "reliability")):
        verdict = "INCONCLUSIVE"
    elif efficiency_status == "UNKNOWN":
        verdict = "INCONCLUSIVE"
    elif efficiency_status == "FAIL":
        verdict = "REJECTED_INSUFFICIENT_EFFICIENCY_GAIN"
    else:
        verdict = "ELIGIBLE_FOR_HUMAN_REVIEW"
    report["verdict"] = verdict
    if verdict not in ("INVALID_EXPERIMENT", "INCONCLUSIVE"):
        report["candidate"]["status"] = "OFFLINE_EVALUATED"
        report["candidate"]["validation_status"] = "OFFLINE_EVALUATED"
    return _finish(report)


def _check_root(root):
    root = Path(root)
    if ".." in root.parts:
        raise SchemaError("PATH_TRAVERSAL_REJECTED")
    if os.path.lexists(root):
        if root.is_symlink() or not root.is_dir():
            raise SchemaError("UNSAFE_RUNS_ROOT")
    else:
        parent = root.parent
        if not parent.is_dir() or parent.is_symlink():
            raise SchemaError("UNSAFE_DESTINATION_PARENT")
        root.mkdir(mode=0o700)
    current = root
    while True:
        if current.is_symlink():
            raise SchemaError("SYMLINK_DESTINATION_REJECTED")
        if current.parent == current:
            break
        current = current.parent
    return root


def _new_run_directory(run_id):
    run_id = _identifier(run_id)
    if run_id == "holdout-ledgers":
        raise SchemaError("RESERVED_RUN_ID")
    root = _check_root(RUNS_ROOT)
    destination = root / run_id
    if destination.parent != root or os.path.lexists(destination):
        raise SchemaError("WRITE_ONCE_DESTINATION_EXISTS")
    destination.mkdir(mode=0o700)
    return destination


def _exclusive_write(path, content):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
    except (OSError, ValueError):
        raise SchemaError("EXCLUSIVE_WRITE_FAILED") from None
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
    except OSError:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise SchemaError("EXCLUSIVE_WRITE_FAILED") from None


def _consume_global_holdout(manifest, destination):
    ledger_root = _check_root(RUNS_ROOT / "holdout-ledgers")
    ledger = ledger_root / (manifest["dataset"]["holdout_bound_key"] + ".json")
    entry = consume_holdout(
        ledger, manifest["experiment_id"], manifest["candidate"]["sha256"],
        manifest["manifest_sha256"],
    )
    copied = {"schema": "holdout-ledger/v1", "consumptions": [entry]}
    _exclusive_write(destination / "holdout-ledger.json", canonical_json(copied))


def stage_manifest(manifest, run_id):
    """Freeze candidate and manifest and consume holdout before any holdout open."""
    destination = _new_run_directory(run_id)
    frozen = freeze_manifest(manifest, destination / "manifest.json")
    if frozen["experiment_id"] != run_id:
        raise SchemaError("EXPERIMENT_ID_MISMATCH")
    _consume_global_holdout(frozen, destination)
    return frozen, destination


def _stage_frozen(manifest, run_id):
    _validate_frozen(manifest)
    destination = _new_run_directory(run_id)
    _exclusive_write(destination / "manifest.json", canonical_json(manifest))
    _consume_global_holdout(manifest, destination)
    return destination


REPORT_FIELDS = (
    "schema", "experiment_id", "manifest", "manifest_sha256", "candidate", "verdict",
    "classification", "installed", "promotion", "real_campaign_execution", "errors",
    "warnings", "gates", "arms", "sample_size", "efficiency", "budgets",
    "non_inferiority", "statistical_confidence", "holdout", "limitations", "report_sha256",
)
EVIDENCE_FIELDS = (
    "schema", "experiment_id", "manifest_sha256", "candidate_configuration_sha256",
    "hypothesis_evidence_refs", "analysis_run_ids", "arms", "sample_size", "gates",
    "efficiency", "budgets",
)
AGGREGATE_FIELDS = (
    "run_count", "accepted_count", "token_totals", "total_tokens", "total_cost",
    "tokens_per_accepted", "cost_per_accepted", "label", "attempted_run_count",
    "outcome_counts", "failure_count", "abandonment_count", "timed_out_count",
    "wall_time_ms", "wall_time_ms_total", "retry_totals", "intervention_totals",
    "missing_data", "usage_complete", "agent_totals", "retry_usage", "by_task_class",
    "by_workflow_phase", "invocation_counts", "accepted_vs_rejected", "fact_labels",
)
TOKEN_TOTAL_FIELDS = (
    "fresh_input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "total_tokens",
)


def _closed(value, required, optional=()):
    _exact_keys(value, required, optional)


def _validate_aggregate_schema(aggregate):
    _closed(aggregate, AGGREGATE_FIELDS)
    _closed(aggregate["token_totals"], TOKEN_TOTAL_FIELDS)
    _closed(aggregate["outcome_counts"], ("accepted", "rejected", "failed", "abandoned", "timed_out"))
    _closed(aggregate["wall_time_ms"], ("median", "min", "max", "missing"))
    _closed(
        aggregate["retry_totals"],
        ("median", "min", "max", "missing", "total_retries"),
    )
    _closed(
        aggregate["intervention_totals"],
        ("median", "min", "max", "missing", "total_human_interventions"),
    )
    _closed(aggregate["missing_data"], (
        "usage", "timing", "retries", "human_interventions", "acceptance", "ci",
        "agent_attribution", "outcome",
    ))
    agents = aggregate["agent_totals"]
    _closed(agents, ("lead", "subagent", "by_agent"))
    for tokens in agents["by_agent"].values():
        _closed(tokens, TOKEN_TOTAL_FIELDS)
    for name in ("lead", "subagent"):
        if agents[name] is not None:
            _closed(agents[name], TOKEN_TOTAL_FIELDS)
    _closed(aggregate["retry_usage"], (
        "retry_tokens", "retry_cost", "rework_tokens", "rework_cost",
    ))
    for nested in aggregate["by_task_class"].values():
        _validate_aggregate_schema(nested)
    for phase in aggregate["by_workflow_phase"].values():
        _closed(phase, TOKEN_TOTAL_FIELDS + ("cost", "label"))
    _closed(aggregate["invocation_counts"], ("total", "unique", "missing", "by_phase"))
    summaries = aggregate["accepted_vs_rejected"]
    _closed(summaries, ("accepted", "rejected", "non_accepted"))
    for summary in summaries.values():
        _closed(summary, (
            "run_count", "accepted_count", "token_totals", "total_tokens", "total_cost",
            "tokens_per_accepted", "cost_per_accepted",
        ))
        _closed(summary["token_totals"], TOKEN_TOTAL_FIELDS)
    _closed(aggregate["fact_labels"], (
        "attempted_run_count", "outcome_counts", "total_tokens", "total_cost",
        "tokens_per_accepted", "cost_per_accepted", "agent_totals", "retry_usage",
        "wall_time_ms", "human_interventions", "retries",
    ))


def _validate_evaluation_schema(arms, samples, gates, efficiency, budgets):
    if arms:
        _closed(arms, ("development", "holdout"))
        for split in arms.values():
            _closed(split, ("baseline", "candidate"))
            for aggregate in split.values():
                _validate_aggregate_schema(aggregate)
    if samples:
        _closed(samples, ("development", "holdout"))
        for split in samples.values():
            _closed(split, ("baseline", "candidate"))
            for sample in split.values():
                _closed(sample, (
                    "tasks", "runs", "repeats_per_task", "accepted_observations", "inadequate",
                ))
    _closed(gates, GATES)
    gate_optional = {
        "safety": ("safety_floors", "exceeded", "unknown"),
        "verification": ("basis", "actual_verification_json"),
        "ci": ("required", "baseline_rate", "candidate_rate"),
        "quality": ("critical_zero_regression", "splits", "baseline_rate", "candidate_rate"),
        "completeness": ("critical_zero_regression", "splits", "baseline_rate", "candidate_rate"),
        "reliability": (
            "regressions", "missing", "measurements", "out_of_scope_edits", "missed_findings",
        ),
        "efficiency": ("threshold", "splits"),
        "sample_adequacy": ("inadequate", "inadequate_samples", "missing"),
    }
    for name, gate in gates.items():
        _closed(gate, ("status", "reasons"), gate_optional[name])
        if name in ("quality", "completeness") and "splits" in gate:
            _closed(gate["splits"], ("development", "holdout"))
            for result in gate["splits"].values():
                _closed(result, ("status", "reasons"), (
                    "baseline_rate", "candidate_rate", "required_rate", "critical_zero_regression",
                ))
    reliability = gates["reliability"]
    if "measurements" in reliability:
        _closed(reliability["measurements"], ("development", "holdout"))
        for split in reliability["measurements"].values():
            _closed(split, (
                "retries", "human_interventions", "later_defects", "failures",
                "abandonment", "timed_out",
            ))
            for pair in split.values():
                _closed(pair, ("baseline", "candidate"))
    if efficiency:
        _closed(efficiency, ("development", "holdout"))
        for result in efficiency.values():
            _closed(result, (
                "baseline_tokens_per_accepted", "candidate_tokens_per_accepted", "reduction",
                "numerator", "denominator",
            ))
    if "splits" in gates["efficiency"]:
        _closed(gates["efficiency"]["splits"], ("development", "holdout"))
        for result in gates["efficiency"]["splits"].values():
            _closed(result, (
                "baseline_tokens_per_accepted", "candidate_tokens_per_accepted", "reduction",
                "numerator", "denominator",
            ))
    if budgets:
        _closed(budgets, ("run", "campaign"))
        _closed(budgets["run"], ("baseline", "candidate"))
        for result in budgets["run"].values():
            _closed(result, ("status", "exceeded", "unknown", "measured", "limits"))
            _closed(result["measured"], BUDGET_DIMENSIONS)
            _closed(result["limits"], BUDGET_DIMENSIONS)
        campaign = budgets["campaign"]
        _closed(
            campaign,
            ("status", "exceeded", "unknown", "measured", "limits"),
            ("real_campaign_confirmation",),
        )
        _closed(campaign["measured"], CAMPAIGN_BUDGET_DIMENSIONS)
        _closed(campaign["limits"], CAMPAIGN_BUDGET_DIMENSIONS)


def _validate_report_schema(report):
    _closed(report, REPORT_FIELDS)
    _closed(report["non_inferiority"], (
        "quality_margin", "completeness_margin", "reliability_margin", "critical_workflows",
        "lower_risk_task_ids", "prominent_warning",
    ))
    _closed(report["holdout"], ("consumption", "reuse", "ledger"))
    _validate_evaluation_schema(
        report["arms"], report["sample_size"], report["gates"],
        report["efficiency"], report["budgets"],
    )


def _validate_report(report, run_id):
    if not isinstance(report, dict) or report.get("schema") != REPORT_SCHEMA:
        raise SchemaError("EXPERIMENT_REPORT_REQUIRED")
    run_id = _identifier(run_id)
    supplied = report.get("report_sha256")
    body = copy.deepcopy(report)
    body.pop("report_sha256", None)
    if not isinstance(supplied, str) or hashlib.sha256(canonical_json(body)).hexdigest() != supplied:
        raise SchemaError("REPORT_HASH_MISMATCH")
    if report.get("verdict") not in VERDICTS or report.get("experiment_id") != run_id:
        raise SchemaError("INVALID_EXPERIMENT_REPORT")
    candidate_hash = _validate_frozen(report["manifest"])
    if report["manifest"]["experiment_id"] != run_id or report.get("manifest_sha256") != report["manifest"]["manifest_sha256"]:
        raise SchemaError("EXPERIMENT_ID_MISMATCH")
    expected_boundaries = _new_report(report["manifest"], candidate_hash)
    execution = report["manifest"]["execution"]
    if (
        report["installed"] is not False
        or report["promotion"] != "HUMAN_REVIEW_REQUIRED"
        or report["real_campaign_execution"] != "NOT_IMPLEMENTED"
        or execution["sandbox"] != "offline-only"
        or execution["network"] is not False
        or report["holdout"] != HOLDOUT_POLICY
        or report["warnings"] != WARNINGS
        or report["limitations"] != list(LIMITATIONS)
        or report["non_inferiority"] != expected_boundaries["non_inferiority"]
        or report["statistical_confidence"] != "NOT_CLAIMED"
        or report["classification"] not in ("EFFICIENCY_CANDIDATE", "QUALITY_CANDIDATE_NOT_EFFICIENCY")
    ):
        raise SchemaError("INVALID_ARTIFACT_BOUNDARY")
    expected_candidate = _candidate(report["manifest"], candidate_hash)
    expected_status = "UNVALIDATED" if report["verdict"] in ("INVALID_EXPERIMENT", "INCONCLUSIVE") else "OFFLINE_EVALUATED"
    expected_candidate["status"] = expected_status
    expected_candidate["validation_status"] = expected_status
    if report["candidate"] != expected_candidate:
        raise SchemaError("CANDIDATE_CONFIGURATION_CHANGED")
    if report["verdict"] == "ELIGIBLE_FOR_HUMAN_REVIEW" and (
        expected_status != "OFFLINE_EVALUATED"
        or any(report["gates"].get(name, {}).get("status") != "PASS" for name in GATES)
    ):
        raise SchemaError("UNVALIDATED_CANDIDATE_NOT_ELIGIBLE")
    forbidden = {
        "command", "cwd", "root", "output_tail", "repository", "repository_identity",
        "url", "urls", "raw_prompt", "source", "secret", "secrets", "password",
        "passwords", "credential", "credentials", "api_key", "access_token",
        "raw_content", "raw_output",
    }

    def check(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key.lower() in forbidden:
                    raise SchemaError("SENSITIVE_ARTIFACT_FIELD")
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        elif isinstance(value, str):
            if "://" in value or value.lower().startswith(("www.", "data:")):
                raise SchemaError("SENSITIVE_ARTIFACT_URL")
            if "canary" in value.lower():
                raise SchemaError("SENSITIVE_ARTIFACT_CONTENT")
    check(report)
    _validate_report_schema(report)


def _diff(report):
    intervention = report["manifest"]["candidate"]["intervention"]
    lines = [
        "--- frozen-baseline-configuration",
        "+++ restricted-candidate-configuration",
        "@@ declarative configuration only; no file is modified @@",
        "config_version: " + report["manifest"]["config_version"],
        "+intervention.class: " + intervention["class"],
    ]
    for key, value in sorted(intervention["parameters"].items()):
        lines.append("+intervention.parameters.%s: %s" % (key, json.dumps(value, sort_keys=True)))
    lines.extend(("+installation: UNINSTALLED", "+promotion: HUMAN_REVIEW_REQUIRED", ""))
    return "\n".join(lines).encode("utf-8")


def write_staged_artifacts(report, destination):
    """Finish a previously frozen directory without replacing its manifest/ledger."""
    run_id = report.get("experiment_id") if isinstance(report, dict) else None
    _validate_report(report, run_id)
    destination = Path(destination)
    root = _check_root(RUNS_ROOT)
    expected = root / run_id
    if destination != expected or destination.is_symlink() or not destination.is_dir():
        raise SchemaError("UNSAFE_ARTIFACT_DESTINATION")
    try:
        manifest_bytes = (destination / "manifest.json").read_bytes()
        ledger = load_json_object((destination / "holdout-ledger.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise SchemaError("STAGED_BINDING_UNREADABLE") from None
    expected_ledger = {
        "schema": "holdout-ledger/v1",
        "consumptions": [{
            "experiment_id": run_id,
            "candidate_hash": report["manifest"]["candidate"]["sha256"],
            "manifest_hash": report["manifest"]["manifest_sha256"],
            "status": "CONSUMED",
        }],
    }
    if manifest_bytes != canonical_json(report["manifest"]) or ledger != expected_ledger:
        raise SchemaError("STAGED_BINDING_MISMATCH")
    candidate_dir = destination / "candidate"
    if os.path.lexists(candidate_dir):
        raise SchemaError("WRITE_ONCE_DESTINATION_EXISTS")
    candidate_dir.mkdir(mode=0o700)
    evidence = {
        "schema": "offline-experiment-evidence/v1",
        "experiment_id": run_id,
        "manifest_sha256": report["manifest_sha256"],
        "candidate_configuration_sha256": report["candidate"]["configuration_sha256"],
        "hypothesis_evidence_refs": copy.deepcopy(report["manifest"]["candidate"].get("evidence_refs", [])),
        "analysis_run_ids": copy.deepcopy(report["manifest"]["candidate"].get("analysis_run_ids", [])),
        "arms": copy.deepcopy(report["arms"]),
        "sample_size": copy.deepcopy(report["sample_size"]),
        "gates": copy.deepcopy(report["gates"]),
        "efficiency": copy.deepcopy(report["efficiency"]),
        "budgets": copy.deepcopy(report["budgets"]),
    }
    _closed(evidence, EVIDENCE_FIELDS)
    _validate_evaluation_schema(
        evidence["arms"], evidence["sample_size"], evidence["gates"],
        evidence["efficiency"], evidence["budgets"],
    )
    limitations = "# Limitations\n\n" + "\n".join("- " + item for item in LIMITATIONS) + "\n- This uninstalled proposal requires human promotion; it is not an approval.\n"
    rollback = (
        "# Rollback\n\nThe candidate was never installed. Discard this uninstalled experiment directory. "
        "Any restoration to the frozen baseline requires separate HUMAN review. No agent, hook, setting, "
        "installed configuration, or default branch is changed by this proposal.\n"
    )
    outputs = {
        "evidence.json": canonical_json(evidence),
        "report.json": canonical_json(report),
        "proposal.diff": _diff(report),
        "limitations.md": limitations.encode("utf-8"),
        "rollback.md": rollback.encode("utf-8"),
        "candidate/candidate.json": canonical_json(report["candidate"]),
    }
    for name, content in outputs.items():
        _exclusive_write(destination / name, content)
    return destination


def write_artifacts(report, run_id):
    """Create one new contained, uninstalled proposal; never overwrite or promote."""
    run_id = _identifier(run_id)
    _validate_report(report, run_id)
    destination = _stage_frozen(report["manifest"], run_id)
    return write_staged_artifacts(report, destination)
