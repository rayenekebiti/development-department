"""Deterministic, all-attempted-run aggregation with explicit missing states."""
from decimal import Decimal, localcontext
from fractions import Fraction

from optimize.schemas import (
    BUDGET_DIMENSIONS,
    OUTCOMES,
    PRICE_FIELDS,
    TOKEN_FIELDS,
    SchemaError,
    _exact_keys,
    _integer,
    _is_missing,
    decimal_string,
    validate_run_record,
    validate_token_usage,
)


LABELS = ("OBSERVED", "DERIVED", "HYPOTHESIZED", "UNKNOWN")


def _fail(code):
    raise SchemaError(code)


def _empty_tokens():
    return {key: 0 for key in TOKEN_FIELDS}


def _add_tokens(target, record):
    for key in TOKEN_FIELDS:
        target[key] += record[key]
    return target


def _with_total(tokens):
    if tokens is None:
        return {**{key: None for key in TOKEN_FIELDS}, "total_tokens": None}
    return {**tokens, "total_tokens": sum(tokens.values())}


def _decimal_text(value):
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _cost(tokens, pricing):
    if tokens is None:
        return None
    digits = sum(len(str(tokens[key])) for key in TOKEN_FIELDS)
    digits += sum(len(pricing[key].replace(".", "")) for key in PRICE_FIELDS)
    with localcontext() as context:
        context.prec = max(50, digits + 20)
        value = Decimal(0)
        for token_key, price_key in zip(TOKEN_FIELDS, PRICE_FIELDS):
            value += Decimal(tokens[token_key]) * Decimal(pricing[price_key]) / Decimal(1_000_000)
        return _decimal_text(value)


def _terminating_scale(value):
    denominator = value.denominator
    twos = 0
    fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    return max(twos, fives) if denominator == 1 else None


def _ratio(numerator, denominator):
    if numerator is None or denominator == 0:
        return None
    exact = Fraction(Decimal(numerator)) / denominator
    scale = _terminating_scale(exact)
    with localcontext() as context:
        context.prec = max(
            60, len(str(abs(exact.numerator))) + len(str(exact.denominator)) + (scale or 0) + 20,
        )
        return _decimal_text(Decimal(exact.numerator) / Decimal(exact.denominator))


def _ratio_label(value, numerator, denominator):
    if value is None:
        return "UNKNOWN"
    exact = Fraction(Decimal(numerator)) / denominator
    return "DERIVED" if _terminating_scale(exact) is not None else "DERIVED_ROUNDED"


def _median(measured):
    if not measured:
        return None
    middle = len(measured) // 2
    if len(measured) % 2:
        return measured[middle]
    exact = Fraction(measured[middle - 1] + measured[middle], 2)
    if exact.denominator == 1:
        return exact.numerator
    return {"numerator": exact.numerator, "denominator": exact.denominator}


def _distribution(values):
    measured = sorted(value for value in values if isinstance(value, int) and not isinstance(value, bool))
    return {
        "median": _median(measured),
        "min": measured[0] if measured else None,
        "max": measured[-1] if measured else None,
        "missing": len(values) - len(measured),
    }


def _sum_or_unknown(values):
    if any(not isinstance(value, int) or isinstance(value, bool) for value in values):
        return None
    return sum(values)


def _agent_coverage(run, records):
    if not records or not run["usage_ids"]:
        return False
    declared = {agent["agent_id"] for agent in run["agents"]}
    measured = {record["agent"]["agent_id"] for record in records}
    return declared == measured and all(not _is_missing(record["invocation_id"]) for record in records)


def _sum_records(records):
    tokens = _empty_tokens()
    for record in records:
        _add_tokens(tokens, record)
    return tokens


def _group_summary(group_runs, primary_by_run, pricing, missing_usage=()):
    complete = all(
        run["run_id"] not in missing_usage and primary_by_run.get(run["run_id"])
        for run in group_runs
    )
    tokens = _empty_tokens()
    if complete:
        for run in group_runs:
            for record in primary_by_run[run["run_id"]]:
                _add_tokens(tokens, record)
    else:
        tokens = None
    accepted = sum(run["outcome"] == "accepted" for run in group_runs)
    totals = _with_total(tokens)
    cost = _cost(tokens, pricing) if pricing is not None else None
    return {
        "run_count": len(group_runs),
        "accepted_count": accepted,
        "token_totals": totals,
        "total_tokens": totals["total_tokens"] if totals is not None else None,
        "total_cost": cost,
        "tokens_per_accepted": _ratio(totals["total_tokens"], accepted) if totals is not None else None,
        "cost_per_accepted": _ratio(cost, accepted) if cost is not None else None,
    }


def aggregate_arm(runs, usage, _include_task_classes=True):
    if not isinstance(runs, list) or not isinstance(usage, list):
        _fail("ARRAY_REQUIRED")
    canonical_runs = [validate_run_record(record) for record in runs]
    canonical_usage = [validate_token_usage(record) for record in usage]
    run_ids = [record["run_id"] for record in canonical_runs]
    usage_ids = [record["usage_id"] for record in canonical_usage]
    if len(set(run_ids)) != len(run_ids):
        _fail("DUPLICATE_RUN_ID")
    if len(set(usage_ids)) != len(usage_ids):
        _fail("DUPLICATE_USAGE_ID")
    by_id = {record["run_id"]: record for record in canonical_runs}
    linked = {run_id: [] for run_id in run_ids}
    for record in canonical_usage:
        if record["run_id"] not in by_id:
            _fail("CROSS_RUN_USAGE_REFERENCE")
        run = by_id[record["run_id"]]
        declared = run["usage_ids"]
        if declared and record["usage_id"] not in declared:
            _fail("UNDECLARED_USAGE_LINKAGE")
        if record["scope"] == "agent" and record["agent"] not in run["agents"]:
            _fail("INVALID_AGENT_ATTRIBUTION")
        linked[record["run_id"]].append(record)
    pricing = None
    for record in canonical_usage:
        if pricing is None:
            pricing = record["pricing"]
        elif record["pricing"] != pricing:
            _fail("INCOMPATIBLE_PRICING")

    # Run-scope records are authoritative. Agent records are attribution only and
    # are never added a second time. Agent-only totals require complete coverage.
    primary_by_run = {}
    agent_by_run = {}
    agent_coverage = {}
    for run_id in run_ids:
        run = by_id[run_id]
        records = sorted(linked[run_id], key=lambda item: item["usage_id"])
        agent_by_run[run_id] = [
            record for record in records
            if record["scope"] == "agent" and "agent_telemetry" not in run["missing_data"]
        ]
        run_scope = [record for record in records if record["scope"] == "run"]
        agent_coverage[run_id] = _agent_coverage(run, agent_by_run[run_id])
        if run_scope and agent_by_run[run_id]:
            run_tokens = _sum_records(run_scope)
            agent_tokens = _sum_records(agent_by_run[run_id])
            if not agent_coverage[run_id] or run_tokens != agent_tokens:
                _fail("RUN_AGENT_USAGE_MISMATCH")
        primary_by_run[run_id] = run_scope or agent_by_run[run_id]

    missing_usage = {
        run["run_id"] for run in canonical_runs
        if "usage" in run["missing_data"]
        or not primary_by_run[run["run_id"]]
        or (not any(record["scope"] == "run" for record in linked[run["run_id"]])
            and not agent_coverage[run["run_id"]])
        or set(run["usage_ids"]) - {record["usage_id"] for record in linked[run["run_id"]]}
    }
    result = _group_summary(canonical_runs, primary_by_run, pricing, missing_usage)
    result["label"] = "DERIVED"
    result["attempted_run_count"] = len(canonical_runs)
    result["outcome_counts"] = {
        outcome: sum(run["outcome"] == outcome for run in canonical_runs) for outcome in OUTCOMES
    }
    result["failure_count"] = result["outcome_counts"]["failed"]
    result["abandonment_count"] = result["outcome_counts"]["abandoned"]
    result["timed_out_count"] = result["outcome_counts"]["timed_out"]
    durations = [run["duration_ms"] for run in canonical_runs]
    retries = [run["retries"] for run in canonical_runs]
    interventions = [run["human_interventions"] for run in canonical_runs]
    result["wall_time_ms"] = _distribution(durations)
    result["wall_time_ms_total"] = _sum_or_unknown(durations)
    result["retry_totals"] = {**_distribution(retries), "total_retries": _sum_or_unknown(retries)}
    result["intervention_totals"] = {
        **_distribution(interventions), "total_human_interventions": _sum_or_unknown(interventions),
    }
    result["missing_data"] = {
        "usage": len(missing_usage),
        "timing": sum(_is_missing(run["duration_ms"]) for run in canonical_runs),
        "retries": sum(_is_missing(run["retries"]) for run in canonical_runs),
        "human_interventions": sum(_is_missing(run["human_interventions"]) for run in canonical_runs),
        "acceptance": sum(_is_missing(run["acceptance"]) for run in canonical_runs),
        "ci": sum(_is_missing(run["ci"]) for run in canonical_runs),
        "agent_attribution": sum(not agent_by_run[run_id] for run_id in run_ids),
        "outcome": sum("outcome" in run["missing_data"] for run in canonical_runs),
    }
    result["usage_complete"] = result["missing_data"]["usage"] == 0

    agent_records = [record for run_id in run_ids for record in agent_by_run[run_id]]
    if agent_records:
        by_classification = {}
        by_agent = {}
        for classification in ("lead", "subagent"):
            selected = [record for record in agent_records if record["agent"]["classification"] == classification]
            tokens = _empty_tokens()
            for record in selected:
                _add_tokens(tokens, record)
            by_classification[classification] = _with_total(tokens) if selected else None
        for agent_id in sorted({record["agent"]["agent_id"] for record in agent_records}):
            tokens = _empty_tokens()
            for record in agent_records:
                if record["agent"]["agent_id"] == agent_id:
                    _add_tokens(tokens, record)
            by_agent[agent_id] = _with_total(tokens)
        result["agent_totals"] = {**by_classification, "by_agent": by_agent}
        agent_label = "DERIVED" if all(
            agent_coverage[run_id] for run_id in run_ids if agent_by_run[run_id]
        ) else "UNKNOWN"
    else:
        result["agent_totals"] = {"lead": None, "subagent": None, "by_agent": {}}
        agent_label = "UNKNOWN"

    primary = [record for run_id in run_ids for record in primary_by_run[run_id]]
    phase_missing = any("workflow_phase" in run["missing_data"] for run in canonical_runs)
    phase_primary = [] if phase_missing else primary
    invocation_missing = {
        run["run_id"] for run in canonical_runs if "invocations" in run["missing_data"]
    }
    retry_records = [record for record in primary if not _is_missing(record["retry_id"])]
    rework_records = [
        record for record in phase_primary
        if not _is_missing(record["workflow_phase"]) and record["workflow_phase"] in ("rework", "retry", "repair")
    ]
    retry_usage = {}
    for name, records in (("retry", retry_records), ("rework", rework_records)):
        tokens = _empty_tokens()
        for record in records:
            _add_tokens(tokens, record)
        retry_usage[name + "_tokens"] = _with_total(tokens)["total_tokens"] if records else None
        retry_usage[name + "_cost"] = _cost(tokens, pricing) if records and pricing is not None else None
    result["retry_usage"] = retry_usage

    result["by_task_class"] = {}
    if _include_task_classes:
        for task_class in sorted({run["task_class"] for run in canonical_runs}):
            selected_runs = [run for run in canonical_runs if run["task_class"] == task_class]
            selected_ids = {run["run_id"] for run in selected_runs}
            selected_usage = [record for record in canonical_usage if record["run_id"] in selected_ids]
            result["by_task_class"][task_class] = aggregate_arm(
                selected_runs, selected_usage, _include_task_classes=False,
            )

    result["by_workflow_phase"] = {}
    phases = sorted({
        record["workflow_phase"] for record in phase_primary if not _is_missing(record["workflow_phase"])
    })
    for phase in phases:
        tokens = _empty_tokens()
        for record in phase_primary:
            if not _is_missing(record["workflow_phase"]) and record["workflow_phase"] == phase:
                _add_tokens(tokens, record)
        result["by_workflow_phase"][phase] = {
            **_with_total(tokens), "cost": _cost(tokens, pricing), "label": "DERIVED",
        }
    invocation_records = [
        record for record in primary
        if record["run_id"] not in invocation_missing and not _is_missing(record["invocation_id"])
    ]
    result["invocation_counts"] = {
        "total": len(invocation_records),
        "unique": len({(record["run_id"], record["invocation_id"]) for record in invocation_records}),
        "missing": len(primary) - len(invocation_records),
        "by_phase": {
            phase: sum(
                not _is_missing(record["workflow_phase"]) and record["workflow_phase"] == phase
                for record in invocation_records
            ) for phase in phases
        },
    }
    result["accepted_vs_rejected"] = {}
    for name, selected in (
        ("accepted", [run for run in canonical_runs if run["outcome"] == "accepted"]),
        ("rejected", [run for run in canonical_runs if run["outcome"] == "rejected"]),
        ("non_accepted", [run for run in canonical_runs if run["outcome"] != "accepted"]),
    ):
        result["accepted_vs_rejected"][name] = _group_summary(
            selected, primary_by_run, pricing, missing_usage,
        )

    result["fact_labels"] = {
        "attempted_run_count": "OBSERVED",
        "outcome_counts": "OBSERVED",
        "total_tokens": "DERIVED" if result["token_totals"]["total_tokens"] is not None else "UNKNOWN",
        "total_cost": "DERIVED" if result["total_cost"] is not None else "UNKNOWN",
        "tokens_per_accepted": _ratio_label(
            result["tokens_per_accepted"], result["token_totals"]["total_tokens"], result["accepted_count"],
        ) if result["token_totals"]["total_tokens"] is not None else "UNKNOWN",
        "cost_per_accepted": _ratio_label(
            result["cost_per_accepted"], result["total_cost"], result["accepted_count"],
        ) if result["total_cost"] is not None else "UNKNOWN",
        "agent_totals": agent_label,
        "retry_usage": "DERIVED" if retry_records else "UNKNOWN",
        "wall_time_ms": "DERIVED" if result["wall_time_ms"]["median"] is not None else "UNKNOWN",
        "human_interventions": "DERIVED" if result["intervention_totals"]["total_human_interventions"] is not None else "UNKNOWN",
        "retries": "DERIVED" if result["retry_totals"]["total_retries"] is not None else "UNKNOWN",
    }
    return result


def check_run_budget(aggregate, limits):
    _exact_keys(limits, BUDGET_DIMENSIONS)
    checked = {}
    for key in BUDGET_DIMENSIONS:
        checked[key] = decimal_string(limits[key]) if key == "cost" else _integer(limits[key])
    measured = {
        "total_tokens": aggregate["token_totals"]["total_tokens"] if aggregate["token_totals"] is not None else None,
        "cost": aggregate["total_cost"],
        "wall_time_ms": aggregate["wall_time_ms_total"],
        "human_interventions": aggregate["intervention_totals"]["total_human_interventions"],
        "retries": aggregate["retry_totals"]["total_retries"],
        "failures": aggregate["failure_count"],
    }
    exceeded = []
    unknown = []
    for key in BUDGET_DIMENSIONS:
        if measured[key] is None:
            unknown.append(key)
        elif key == "cost":
            if Decimal(measured[key]) > Decimal(checked[key]):
                exceeded.append(key)
        elif measured[key] > checked[key]:
            exceeded.append(key)
    return {
        "status": "FAIL" if exceeded else ("UNKNOWN" if unknown else "PASS"),
        "exceeded": sorted(exceeded),
        "unknown": sorted(unknown),
        "measured": measured,
        "limits": checked,
    }
