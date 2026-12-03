"""Closed, sanitized canonical records for offline efficiency analysis.

``cache_creation_tokens`` is accepted only as an input alias for the canonical
``cache_write_tokens`` field. No provider-specific record shape is accepted.
"""
import copy
import json
import re


RUN_SCHEMA = "offline-run/v1"
TOKEN_SCHEMA = "offline-token-usage/v1"
MAX_TOKEN_COUNT = 2**63 - 1
MISSING_STATES = ("NOT_RECORDED", "NOT_APPLICABLE")
CAMPAIGN_BUDGET_DIMENSIONS = (
    "analyzer_calls", "experiments", "parallel_runs", "retries", "wall_seconds",
    "estimated_cost_micros",
)
BUDGET_DIMENSIONS = (
    "total_tokens", "cost", "wall_time_ms", "human_interventions", "retries", "failures",
)
OUTCOMES = ("accepted", "rejected", "failed", "abandoned", "timed_out")
SPLITS = ("analysis", "development", "holdout")
TOKEN_FIELDS = (
    "fresh_input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
)
PRICE_FIELDS = (
    "fresh_input_per_million", "output_per_million", "cache_read_per_million",
    "cache_write_per_million",
)
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
REASON = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
DECIMAL = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
HEX_40 = re.compile(r"^[0-9a-f]{40}$")
HEX_64 = re.compile(r"^[0-9a-f]{64}$")
MISSING_DATA_CODES = {
    "usage", "timing", "retries", "human_interventions", "agent_telemetry",
    "acceptance", "ci", "repository", "base_commit", "final_commit", "model",
    "effort", "delegations", "later_defects", "verification", "finalization",
    "outcome", "agent_events", "workflow_phase", "invocations",
}


class SchemaError(ValueError):
    """A fixed, non-echoing canonical input error."""


def _error(code):
    raise SchemaError(code)


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _error("DUPLICATE_OBJECT_KEY")
        result[key] = value
    return result


def load_json_object(text):
    if not isinstance(text, str):
        _error("JSON_TEXT_REQUIRED")
    try:
        value = json.loads(
            text, object_pairs_hook=_object_pairs,
            parse_constant=lambda _value: _error("INVALID_JSON_CONSTANT"),
        )
    except SchemaError:
        raise
    except (ValueError, TypeError, RecursionError):
        _error("MALFORMED_JSON")
    if not isinstance(value, dict):
        _error("JSON_OBJECT_REQUIRED")
    return value


def canonical_json(value):
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        _error("NOT_CANONICAL_JSON")


def _exact_keys(value, required, optional=()):
    if not isinstance(value, dict):
        _error("OBJECT_REQUIRED")
    required = set(required)
    allowed = required | set(optional)
    if set(value) - allowed:
        _error("UNKNOWN_FIELD")
    if required - set(value):
        _error("MISSING_FIELD")


def _safe_string(value, code="INVALID_STRING"):
    if not isinstance(value, str) or not value or len(value) > 256:
        _error(code)
    lowered = value.lower()
    if "://" in value or lowered.startswith(("www.", "data:")) or "\x00" in value:
        _error("UNSAFE_STRING")
    return value


def _identifier(value):
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        _error("INVALID_IDENTIFIER")
    return value


def _integer(value, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        _error("INVALID_NONNEGATIVE_INTEGER")
    if maximum is not None and value > maximum:
        _error("INTEGER_OUT_OF_RANGE")
    return value


def decimal_string(value):
    if not isinstance(value, str) or len(value) > 128 or not DECIMAL.fullmatch(value):
        _error("INVALID_DECIMAL_STRING")
    return value


def missing(state="NOT_RECORDED", reason="not_recorded"):
    return {"state": state, "reason": reason}


def _missing(value):
    _exact_keys(value, ("state", "reason"))
    if value["state"] not in MISSING_STATES:
        _error("INVALID_MISSING_STATE")
    if not isinstance(value["reason"], str) or not REASON.fullmatch(value["reason"]):
        _error("INVALID_MISSING_REASON")
    return copy.deepcopy(value)


def _is_missing(value):
    return isinstance(value, dict) and set(value) == {"state", "reason"} and value.get("state") in MISSING_STATES


def _optional_string(value):
    return _missing(value) if _is_missing(value) else _safe_string(value)


def _optional_commit(value):
    if _is_missing(value):
        return _missing(value)
    if not isinstance(value, str) or not HEX_40.fullmatch(value):
        _error("INVALID_COMMIT")
    return value


def _optional_integer(value, maximum=None):
    return _missing(value) if _is_missing(value) else _integer(value, maximum)


def _id_list(value, unique=True):
    if not isinstance(value, list):
        _error("ARRAY_REQUIRED")
    result = [_identifier(item) for item in value]
    if unique and len(set(result)) != len(result):
        _error("DUPLICATE_IDENTIFIER")
    return result


RUN_REQUIRED = (
    "schema", "run_id", "task_id", "task_class", "config_version", "configuration_sha256",
    "arm", "split",
)
RUN_OPTIONAL = (
    "outcome", "repository", "base_commit", "final_commit", "agents", "agent_events", "model", "effort",
    "usage_ids", "started_at", "finished_at", "duration_ms", "delegations", "retries",
    "verification_ids", "finalization_ids", "ci", "acceptance", "human_interventions",
    "later_defects", "missing_data",
)


def _validate_agents(value):
    if not isinstance(value, list):
        _error("ARRAY_REQUIRED")
    result = []
    for agent in value:
        _exact_keys(agent, ("agent_id", "role", "classification"))
        if agent["classification"] not in ("lead", "subagent"):
            _error("INVALID_AGENT_CLASSIFICATION")
        result.append({
            "agent_id": _identifier(agent["agent_id"]),
            "role": _identifier(agent["role"]),
            "classification": agent["classification"],
        })
    if len({agent["agent_id"] for agent in result}) != len(result):
        _error("DUPLICATE_AGENT_ID")
    return result


def _validate_agent_events(value):
    if not isinstance(value, list):
        _error("ARRAY_REQUIRED")
    result = []
    for event in value:
        _exact_keys(event, ("event_id", "agent_id", "event", "timestamp"), ("delegation_id", "retry_id"))
        normalized = {
            "event_id": _identifier(event["event_id"]),
            "agent_id": _identifier(event["agent_id"]),
            "event": _identifier(event["event"]),
            "timestamp": _safe_string(event["timestamp"]),
        }
        for key in ("delegation_id", "retry_id"):
            normalized[key] = _identifier(event[key]) if key in event else missing("NOT_APPLICABLE", "not_supplied")
        result.append(normalized)
    if len({event["event_id"] for event in result}) != len(result):
        _error("DUPLICATE_EVENT_ID")
    return result


def _validate_ci(value):
    if _is_missing(value):
        return _missing(value)
    _exact_keys(value, ("outcome", "checked_commit"))
    if value["outcome"] not in ("PASS", "FAIL", "UNKNOWN"):
        _error("INVALID_CI_OUTCOME")
    return {"outcome": value["outcome"], "checked_commit": _optional_commit(value["checked_commit"])}


def _validate_acceptance(value):
    if _is_missing(value):
        return _missing(value)
    _exact_keys(value, ("outcome", "evidence_ids"))
    if value["outcome"] not in tuple(item.upper() for item in OUTCOMES) + ("UNKNOWN",):
        _error("INVALID_ACCEPTANCE_OUTCOME")
    return {"outcome": value["outcome"], "evidence_ids": _id_list(value["evidence_ids"])}


def validate_run_record(value):
    _exact_keys(value, RUN_REQUIRED, RUN_OPTIONAL)
    if value["schema"] != RUN_SCHEMA:
        _error("INCOMPATIBLE_RUN_SCHEMA")
    result = {
        "schema": RUN_SCHEMA,
        "run_id": _identifier(value["run_id"]),
        "task_id": _identifier(value["task_id"]),
        "task_class": _identifier(value["task_class"]),
        "config_version": _identifier(value["config_version"]),
        "configuration_sha256": value["configuration_sha256"],
        "arm": _identifier(value["arm"]),
        "split": value["split"],
    }
    if not isinstance(result["configuration_sha256"], str) or not HEX_64.fullmatch(result["configuration_sha256"]):
        _error("INVALID_SHA256")
    outcome = value.get("outcome", missing())
    if _is_missing(outcome):
        result["outcome"] = _missing(outcome)
    elif outcome in OUTCOMES:
        result["outcome"] = outcome
    else:
        _error("INVALID_RUN_OUTCOME")
    if result["split"] not in SPLITS:
        _error("INVALID_SPLIT")
    for key in ("repository", "model", "effort", "started_at", "finished_at"):
        result[key] = _optional_string(value[key]) if key in value else missing()
    for key in ("base_commit", "final_commit"):
        result[key] = _optional_commit(value[key]) if key in value else missing()
    result["agents"] = _validate_agents(value.get("agents", []))
    result["agent_events"] = _validate_agent_events(value.get("agent_events", []))
    for key in ("usage_ids", "verification_ids", "finalization_ids"):
        result[key] = _id_list(value.get(key, []))
    for key in ("duration_ms", "delegations", "retries", "human_interventions", "later_defects"):
        result[key] = _optional_integer(value[key]) if key in value else missing()
    result["ci"] = _validate_ci(value["ci"]) if "ci" in value else missing()
    result["acceptance"] = _validate_acceptance(value["acceptance"]) if "acceptance" in value else missing()
    if not _is_missing(result["acceptance"]):
        outcome_name = None if _is_missing(result["outcome"]) else result["outcome"].upper()
        if result["acceptance"]["outcome"] not in ("UNKNOWN", outcome_name):
            _error("RUN_ACCEPTANCE_OUTCOME_MISMATCH")
    supplied_missing = value.get("missing_data", [])
    if not isinstance(supplied_missing, list) or any(code not in MISSING_DATA_CODES for code in supplied_missing):
        _error("INVALID_MISSING_DATA_MARKER")
    marker_fields = {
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
    inferred = set()
    defaults = {
        "usage": not result["usage_ids"], "agent_telemetry": not result["agents"],
        "verification": not result["verification_ids"], "finalization": not result["finalization_ids"],
        "agent_events": not result["agent_events"],
    }
    for key, absent in defaults.items():
        if absent:
            inferred.add(key)
    for key, marker in (
        ("duration_ms", "timing"), ("started_at", "timing"), ("finished_at", "timing"),
        ("retries", "retries"),
        ("human_interventions", "human_interventions"), ("acceptance", "acceptance"),
        ("ci", "ci"), ("repository", "repository"), ("base_commit", "base_commit"),
        ("final_commit", "final_commit"), ("model", "model"), ("effort", "effort"),
        ("delegations", "delegations"), ("later_defects", "later_defects"),
        ("outcome", "outcome"),
    ):
        if _is_missing(result[key]):
            inferred.add(marker)
    if not _is_missing(result["ci"]) and result["ci"]["outcome"] != "UNKNOWN" and (
        _is_missing(result["ci"]["checked_commit"])
        or _is_missing(result["final_commit"])
        or result["ci"]["checked_commit"] != result["final_commit"]
    ):
        inferred.add("ci")
    if (
        not _is_missing(result["acceptance"])
        and result["acceptance"]["outcome"] == "ACCEPTED"
        and not result["acceptance"]["evidence_ids"]
    ):
        inferred.add("acceptance")
    for marker in supplied_missing:
        populated = any(
            bool(result[field]) if isinstance(result[field], list)
            else not _is_missing(result[field])
            for field in marker_fields[marker]
        )
        if populated and marker not in inferred:
            _error("CONTRADICTORY_MISSING_DATA")
    result["missing_data"] = sorted(inferred | set(supplied_missing))
    return result


TOKEN_REQUIRED = (
    "schema", "usage_id", "run_id", "scope", "fresh_input_tokens", "output_tokens",
    "cache_read_tokens", "pricing",
)
TOKEN_OPTIONAL = (
    "cache_write_tokens", "agent", "retry_id", "attempt", "workflow_phase", "invocation_id",
)


def validate_token_usage(value):
    _exact_keys(value, TOKEN_REQUIRED, TOKEN_OPTIONAL + ("cache_creation_tokens",))
    if value["schema"] != TOKEN_SCHEMA:
        _error("INCOMPATIBLE_TOKEN_SCHEMA")
    value = copy.deepcopy(value)
    if "cache_creation_tokens" in value:
        if "cache_write_tokens" in value:
            _error("AMBIGUOUS_CACHE_WRITE_FIELD")
        value["cache_write_tokens"] = value.pop("cache_creation_tokens")
    if "cache_write_tokens" not in value:
        _error("MISSING_FIELD")
    result = {
        "schema": TOKEN_SCHEMA,
        "usage_id": _identifier(value["usage_id"]),
        "run_id": _identifier(value["run_id"]),
        "scope": value["scope"],
    }
    if result["scope"] not in ("run", "agent"):
        _error("INVALID_USAGE_SCOPE")
    for key in TOKEN_FIELDS:
        result[key] = _integer(value[key], MAX_TOKEN_COUNT)
    pricing = value["pricing"]
    _exact_keys(pricing, ("version", "currency", *PRICE_FIELDS))
    result["pricing"] = {
        "version": _identifier(pricing["version"]),
        "currency": _identifier(pricing["currency"]),
    }
    for key in PRICE_FIELDS:
        result["pricing"][key] = decimal_string(pricing[key])
    if result["scope"] == "agent":
        if "agent" not in value or _is_missing(value["agent"]):
            _error("MEASURED_AGENT_ID_REQUIRED")
        _exact_keys(value["agent"], ("agent_id", "role", "classification"))
        if value["agent"]["classification"] not in ("lead", "subagent"):
            _error("INVALID_AGENT_CLASSIFICATION")
        result["agent"] = {
            "agent_id": _identifier(value["agent"]["agent_id"]),
            "role": _identifier(value["agent"]["role"]),
            "classification": value["agent"]["classification"],
        }
    else:
        result["agent"] = _missing(value["agent"]) if "agent" in value else missing("NOT_APPLICABLE", "run_scope")
        if result["agent"]["state"] != "NOT_APPLICABLE":
            _error("RUN_SCOPE_AGENT_NOT_APPLICABLE")
    for key in ("retry_id", "workflow_phase", "invocation_id"):
        if key in value:
            result[key] = _missing(value[key]) if _is_missing(value[key]) else _identifier(value[key])
        else:
            result[key] = missing("NOT_APPLICABLE" if key == "retry_id" else "NOT_RECORDED", "not_supplied")
    result["attempt"] = _optional_integer(value["attempt"]) if "attempt" in value else missing("NOT_APPLICABLE", "not_supplied")
    retry_present = not _is_missing(result["retry_id"])
    attempt_present = not _is_missing(result["attempt"])
    if retry_present != attempt_present:
        _error("RETRY_ID_AND_ATTEMPT_MUST_BE_PAIRED")
    if attempt_present and result["attempt"] < 2:
        _error("RETRY_ATTEMPT_MUST_BE_AT_LEAST_TWO")
    return result


def _budget_values(value, dimensions, decimal_keys=()):
    _exact_keys(value, dimensions)
    result = {}
    for key in dimensions:
        result[key] = decimal_string(value[key]) if key in decimal_keys else _integer(value[key])
    return result


def check_budget(measured, limits, *, real_campaign=False, operator_confirmed=False):
    """Check campaign budgets; this function never executes a real campaign."""
    if not isinstance(real_campaign, bool) or not isinstance(operator_confirmed, bool):
        _error("INVALID_CAMPAIGN_CONFIRMATION")
    if real_campaign and not operator_confirmed:
        _error("REAL_CAMPAIGN_CONFIRMATION_REQUIRED")
    if real_campaign:
        _error("REAL_CAMPAIGN_NOT_IMPLEMENTED")
    actual = _budget_values(measured, CAMPAIGN_BUDGET_DIMENSIONS)
    maximum = _budget_values(limits, CAMPAIGN_BUDGET_DIMENSIONS)
    exceeded = sorted(key for key in CAMPAIGN_BUDGET_DIMENSIONS if actual[key] > maximum[key])
    return {
        "status": "FAIL" if exceeded else "PASS",
        "exceeded": exceeded,
        "measured": actual,
        "limits": maximum,
        "real_campaign_confirmation": "REQUIRED_SEPARATELY",
    }
