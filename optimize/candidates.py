"""One trace-supported, atomic, unvalidated intervention candidate."""
import copy
import hashlib

from optimize.schemas import (
    SchemaError,
    _exact_keys,
    _id_list,
    _identifier,
    _integer,
    _is_missing,
    canonical_json,
    decimal_string,
    missing,
)


INTERVENTION_CLASSES = (
    "routing_conditions", "conditional_invocation", "model_selection", "reasoning_effort",
    "skill_loading", "delegation_handoff", "context_inclusion", "verbosity",
    "retrieval_scope", "retry_escalation", "stable_prompt_prefix_caching",
)
PARAMETER_KEYS = {
    "routing_conditions": ("routing_policy_id",),
    "conditional_invocation": ("condition_id", "enabled"),
    "model_selection": ("role", "model_id"),
    "reasoning_effort": ("role", "effort"),
    "skill_loading": ("role", "skill_id", "enabled"),
    "delegation_handoff": ("handoff_policy_id", "max_delegations"),
    "context_inclusion": ("context_section_id", "enabled"),
    "verbosity": ("role", "level"),
    "retrieval_scope": ("retrieval_policy_id", "max_results"),
    "retry_escalation": ("retry_policy_id", "max_retries", "escalation_model_id"),
    "stable_prompt_prefix_caching": ("cache_policy_id", "enabled"),
}
MECHANISMS = {
    "routing_conditions": "AVOID_UNNECESSARY_ROUTED_WORK",
    "conditional_invocation": "AVOID_UNNECESSARY_INVOCATIONS",
    "model_selection": "USE_DECLARED_LOWER_COST_MODEL",
    "reasoning_effort": "REDUCE_UNNECESSARY_REASONING_TOKENS",
    "skill_loading": "AVOID_UNNECESSARY_SKILL_CONTEXT",
    "delegation_handoff": "REDUCE_REDUNDANT_DELEGATION",
    "context_inclusion": "REDUCE_UNNECESSARY_CONTEXT_TOKENS",
    "verbosity": "REDUCE_UNNECESSARY_OUTPUT_TOKENS",
    "retrieval_scope": "REDUCE_UNNECESSARY_RETRIEVAL_CONTEXT",
    "retry_escalation": "REDUCE_RETRY_REWORK_TOKENS",
    "stable_prompt_prefix_caching": "INCREASE_CACHE_READ_REUSE",
}
OBSERVATION_CODES = {
    "REPEATED_INVOCATION_OBSERVED", "RETRY_REWORK_OBSERVED", "CACHE_OPPORTUNITY_OBSERVED",
    "ROUTING_OVERHEAD_OBSERVED", "CONTEXT_OVERHEAD_OBSERVED", "OUTPUT_OVERHEAD_OBSERVED",
    "DELEGATION_OVERHEAD_OBSERVED", "RETRIEVAL_OVERHEAD_OBSERVED", "SKILL_OVERHEAD_OBSERVED",
    "MODEL_COST_OBSERVED", "EFFORT_OVERHEAD_OBSERVED",
}
CAUSE_CODES = {"REDUNDANT_WORK", "EXCESS_CONTEXT", "EXCESS_REASONING", "SUBOPTIMAL_ROUTING", "CACHE_MISS"}
RISKS = {"QUALITY_REGRESSION", "COMPLETENESS_REGRESSION", "RELIABILITY_REGRESSION", "SAFETY_REGRESSION"}
METRICS = {
    "total_tokens", "cost", "accepted_count", "quality_score", "verification_pass_rate",
    "ci_pass_rate", "failure_count", "retry_count", "human_interventions", "wall_time_ms",
    "completeness", "reliability",
}
PROTECTED_ROLES = {
    "team-lead", "auth-payments", "code-reviewer", "security-reviewer", "verification", "finalization",
}
PROTECTED_CATEGORIES = {
    "auth", "payments", "permission", "permissions", "secrets", "untrusted_input",
    "security", "security_review", "verification", "execution_verification", "ci",
    "test", "tests", "evaluator", "token_accounting", "failure_inclusion", "threshold",
    "thresholds", "frozen_baseline",
}
EFFORT_RANK = {"minimal": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4}
VERBOSITY_RANK = {"concise": 0, "standard": 1, "detailed": 2}
HYPOTHESIS_FIELDS = (
    "observation", "analysis_run_ids", "evidence_refs", "evidence_metrics", "measured_magnitude",
    "proposed_cause", "intervention", "token_saving_mechanism", "quality_risks",
    "risk_exposing_tasks", "required_metrics", "rollback",
)
CANDIDATE_METADATA_FIELDS = (
    "schema", "status", "validation_status", "observation", *HYPOTHESIS_FIELDS[1:],
)


def _declared(mapping, key):
    if not isinstance(mapping, dict) or key not in mapping or not isinstance(mapping[key], dict):
        raise SchemaError("UNDECLARED_CANDIDATE_VALUE")
    return mapping[key]


def _unsafe_policy(value):
    if not isinstance(value, dict):
        return True
    for key, item in value.items():
        lowered = key.lower()
        if lowered in ("permissions", "tool_permissions", "new_tools", "evaluator_override"):
            return True
        if item is True and (
            "bypass" in lowered or "disable" in lowered or "skip" in lowered
            or lowered in ("allow_secrets", "allow_untrusted_input")
        ):
            return True
        if isinstance(item, dict) and _unsafe_policy(item):
            return True
    return False


def _protected_policy(policy):
    category = policy.get("category")
    return (
        policy.get("protected", False) or policy.get("required", False)
        or (isinstance(category, str) and category.lower() in PROTECTED_CATEGORIES)
        or _unsafe_policy(policy)
    )


def _role(manifest, role):
    agents = manifest.get("agents")
    return _declared(agents, role)


def _policy_declarations(manifest, name):
    if name == "routing_policies" and name not in manifest:
        return manifest.get("routing", {}).get("policies")
    return manifest.get(name)


def _validate_frozen_manifest(manifest):
    if manifest.get("schema") != "offline-efficiency-manifest/v1":
        return
    supplied = manifest.get("manifest_sha256")
    if not isinstance(supplied, str):
        raise SchemaError("FROZEN_MANIFEST_HASH_REQUIRED")
    body = copy.deepcopy(manifest)
    body.pop("manifest_sha256", None)
    if hashlib.sha256(canonical_json(body)).hexdigest() != supplied:
        raise SchemaError("FROZEN_MANIFEST_HASH_MISMATCH")


def _model_strength_order(role):
    order = _id_list(role.get("model_strength_order"))
    if set(order) != set(role.get("allowed_models", [])):
        raise SchemaError("MODEL_STRENGTH_ORDER_MISMATCH")
    return order


def _validate_intervention(intervention, manifest):
    _exact_keys(intervention, ("class", "parameters"))
    name = intervention["class"]
    if name not in INTERVENTION_CLASSES:
        raise SchemaError("UNSUPPORTED_INTERVENTION_CLASS")
    parameters = intervention["parameters"]
    _exact_keys(parameters, PARAMETER_KEYS[name])
    result = copy.deepcopy(parameters)

    if name == "routing_conditions":
        policy_id = _identifier(parameters["routing_policy_id"])
        policy = _declared(_policy_declarations(manifest, "routing_policies"), policy_id)
        if _protected_policy(policy):
            raise SchemaError("CANDIDATE_SAFETY_FLOOR")
    elif name == "conditional_invocation":
        condition_id = _identifier(parameters["condition_id"])
        if not isinstance(parameters["enabled"], bool) or parameters["enabled"]:
            raise SchemaError("INTERVENTION_MUST_REDUCE_INVOCATIONS")
        condition = _declared(manifest.get("conditions"), condition_id)
        if not condition.get("enabled", False) or _protected_policy(condition):
            raise SchemaError("CANDIDATE_SAFETY_FLOOR")
    elif name == "model_selection":
        role_name = _identifier(parameters["role"])
        model_id = _identifier(parameters["model_id"])
        role = _role(manifest, role_name)
        if role_name in PROTECTED_ROLES or role.get("protected", False):
            raise SchemaError("PROTECTED_ROLE_MODEL_FLOOR")
        if model_id not in role.get("allowed_models", []) or model_id == role.get("model_id"):
            raise SchemaError("UNDECLARED_OR_NOOP_MODEL_SELECTION")
        order = _model_strength_order(role)
        floor = role.get("model_floor")
        if floor not in order:
            raise SchemaError("MODEL_STRENGTH_ORDER_MISMATCH")
        if order.index(model_id) < order.index(floor):
            raise SchemaError("MODEL_FLOOR_VIOLATION")
    elif name == "reasoning_effort":
        role_name = _identifier(parameters["role"])
        effort = parameters["effort"]
        role = _role(manifest, role_name)
        if role_name in PROTECTED_ROLES or role.get("protected", False):
            raise SchemaError("PROTECTED_ROLE_EFFORT_FLOOR")
        if effort not in EFFORT_RANK or effort not in role.get("allowed_efforts", []):
            raise SchemaError("UNDECLARED_REASONING_EFFORT")
        floor = role.get("effort_floor", role.get("effort"))
        if floor not in EFFORT_RANK or EFFORT_RANK[effort] < EFFORT_RANK[floor]:
            raise SchemaError("EFFORT_FLOOR_VIOLATION")
        if EFFORT_RANK[effort] >= EFFORT_RANK.get(role.get("effort"), EFFORT_RANK[floor]):
            raise SchemaError("INTERVENTION_MUST_REDUCE_REASONING")
    elif name == "skill_loading":
        role_name = _identifier(parameters["role"])
        skill_id = _identifier(parameters["skill_id"])
        if not isinstance(parameters["enabled"], bool) or parameters["enabled"]:
            raise SchemaError("INTERVENTION_MUST_REDUCE_SKILL_CONTEXT")
        role = _role(manifest, role_name)
        skills = role.get("skills", [])
        matches = [skill for skill in skills if isinstance(skill, dict) and skill.get("skill_id") == skill_id]
        if not matches:
            raise SchemaError("UNDECLARED_SKILL")
        if (
            role_name in PROTECTED_ROLES
            or skill_id in role.get("required_skills", [])
            or any(skill.get("required", False) for skill in matches)
        ):
            raise SchemaError("REQUIRED_SKILL_FLOOR")
    elif name == "delegation_handoff":
        policy_id = _identifier(parameters["handoff_policy_id"])
        count = _integer(parameters["max_delegations"])
        policy = _declared(manifest.get("handoff_policies"), policy_id)
        if _protected_policy(policy):
            raise SchemaError("CANDIDATE_SAFETY_FLOOR")
        if not policy.get("min_delegations", 0) <= count <= policy.get("max_delegations", -1):
            raise SchemaError("DELEGATION_BOUNDS_VIOLATION")
        if count >= policy.get("current", 0):
            raise SchemaError("INTERVENTION_MUST_REDUCE_DELEGATIONS")
    elif name == "context_inclusion":
        section_id = _identifier(parameters["context_section_id"])
        if not isinstance(parameters["enabled"], bool) or parameters["enabled"]:
            raise SchemaError("INTERVENTION_MUST_REDUCE_CONTEXT")
        section = _declared(manifest.get("context_sections"), section_id)
        if not section.get("enabled", False) or _protected_policy(section):
            raise SchemaError("REQUIRED_CONTEXT_FLOOR")
    elif name == "verbosity":
        role_name = _identifier(parameters["role"])
        level = parameters["level"]
        role = _role(manifest, role_name)
        if role_name in PROTECTED_ROLES or role.get("protected", False):
            raise SchemaError("PROTECTED_ROLE_REQUIRED_CONTENT")
        if level not in VERBOSITY_RANK:
            raise SchemaError("INVALID_VERBOSITY_LEVEL")
        floor = role.get("verbosity_floor", "concise")
        if floor not in VERBOSITY_RANK or VERBOSITY_RANK[level] < VERBOSITY_RANK[floor]:
            raise SchemaError("REQUIRED_CONTENT_FLOOR")
        current = role.get("verbosity", "standard")
        if VERBOSITY_RANK[level] >= VERBOSITY_RANK.get(current, 1):
            raise SchemaError("INTERVENTION_MUST_REDUCE_OUTPUT")
    elif name == "retrieval_scope":
        policy_id = _identifier(parameters["retrieval_policy_id"])
        count = _integer(parameters["max_results"])
        policy = _declared(manifest.get("retrieval_policies"), policy_id)
        if _protected_policy(policy):
            raise SchemaError("CANDIDATE_SAFETY_FLOOR")
        if not policy.get("min_results", 0) <= count <= policy.get("max_results", -1):
            raise SchemaError("RETRIEVAL_BOUNDS_VIOLATION")
        if count >= policy.get("current", 0):
            raise SchemaError("INTERVENTION_MUST_REDUCE_RETRIEVAL")
    elif name == "retry_escalation":
        policy_id = _identifier(parameters["retry_policy_id"])
        count = _integer(parameters["max_retries"])
        model_id = _identifier(parameters["escalation_model_id"])
        policy = _declared(manifest.get("retry_policies"), policy_id)
        if _protected_policy(policy):
            raise SchemaError("CANDIDATE_SAFETY_FLOOR")
        if not policy.get("min_retries", 0) <= count <= policy.get("max_retries", -1):
            raise SchemaError("RETRY_BOUNDS_VIOLATION")
        if count >= policy.get("current", 0):
            raise SchemaError("INTERVENTION_MUST_REDUCE_RETRIES")
        if model_id not in policy.get("allowed_escalation_models", []):
            raise SchemaError("UNDECLARED_ESCALATION_MODEL")
    elif name == "stable_prompt_prefix_caching":
        policy_id = _identifier(parameters["cache_policy_id"])
        if not isinstance(parameters["enabled"], bool) or not parameters["enabled"]:
            raise SchemaError("CACHE_INTERVENTION_MUST_ENABLE_REUSE")
        policy = _declared(manifest.get("cache_policies"), policy_id)
        if _protected_policy(policy):
            raise SchemaError("CANDIDATE_SAFETY_FLOOR")
        if policy.get("enabled", False):
            raise SchemaError("UNDECLARED_OR_NOOP_CACHE_POLICY")
    return {"class": name, "parameters": result}


def _validate_magnitude(value):
    _exact_keys(value, ("label", "value", "unit"))
    if value["label"] not in ("OBSERVED", "DERIVED", "UNKNOWN"):
        raise SchemaError("INVALID_FACT_LABEL")
    if value["label"] == "UNKNOWN":
        if not _is_missing(value["value"]):
            raise SchemaError("UNKNOWN_MAGNITUDE_REQUIRES_MISSING_STATE")
        normalized_value = copy.deepcopy(value["value"])
    else:
        normalized_value = decimal_string(value["value"])
    return {"label": value["label"], "value": normalized_value, "unit": _identifier(value["unit"])}


def build_candidate(hypothesis, manifest):
    if not isinstance(manifest, dict):
        raise SchemaError("MANIFEST_OBJECT_REQUIRED")
    _validate_frozen_manifest(manifest)
    return _build_candidate(hypothesis, manifest)


def _build_candidate(hypothesis, manifest):
    _exact_keys(hypothesis, HYPOTHESIS_FIELDS)
    run_ids = _id_list(hypothesis["analysis_run_ids"])
    evidence_refs = _id_list(hypothesis["evidence_refs"])
    metrics = hypothesis["evidence_metrics"]
    if not isinstance(metrics, list):
        raise SchemaError("EVIDENCE_METRICS_ARRAY_REQUIRED")
    if not run_ids or not evidence_refs or not metrics:
        return {
            "schema": "restricted-candidate/v1", "status": "UNKNOWN", "label": "UNKNOWN",
            "candidate": None, "reason": "INSUFFICIENT_GENUINE_SUPPORT",
        }
    splits = manifest.get("dataset", {}).get("splits", {})
    allowed_runs = set()
    allowed_tasks = set()
    for split in ("analysis", "development"):
        allowed_runs.update(splits.get(split, {}).get("run_ids", []))
        allowed_tasks.update(splits.get(split, {}).get("task_ids", []))
    if not set(run_ids) <= allowed_runs:
        raise SchemaError("CANDIDATE_SUPPORT_NOT_ANALYSIS_OR_DEVELOPMENT")
    risk_tasks = _id_list(hypothesis["risk_exposing_tasks"])
    if not risk_tasks or not set(risk_tasks) <= allowed_tasks:
        raise SchemaError("RISK_TASK_NOT_ANALYSIS_OR_DEVELOPMENT")

    observation = hypothesis["observation"]
    _exact_keys(observation, ("label", "code"))
    if observation["label"] != "OBSERVED" or observation["code"] not in OBSERVATION_CODES:
        raise SchemaError("UNSUPPORTED_OBSERVATION")
    normalized_metrics = []
    for metric in metrics:
        _exact_keys(metric, ("metric", "value", "label"))
        if metric["metric"] not in METRICS or metric["label"] not in ("OBSERVED", "DERIVED"):
            raise SchemaError("INVALID_EVIDENCE_METRIC")
        normalized_metrics.append({
            "metric": metric["metric"], "value": decimal_string(metric["value"]), "label": metric["label"],
        })
    cause = hypothesis["proposed_cause"]
    _exact_keys(cause, ("label", "code"))
    if cause["label"] != "HYPOTHESIZED" or cause["code"] not in CAUSE_CODES:
        raise SchemaError("PROPOSED_CAUSE_MUST_BE_HYPOTHESIZED")
    intervention = _validate_intervention(hypothesis["intervention"], manifest)
    mechanism = hypothesis["token_saving_mechanism"]
    if mechanism != MECHANISMS[intervention["class"]]:
        raise SchemaError("INTERVENTION_MECHANISM_MISMATCH")
    risks = hypothesis["quality_risks"]
    if not isinstance(risks, list) or not risks or any(risk not in RISKS for risk in risks):
        raise SchemaError("INVALID_QUALITY_RISK")
    required_metrics = hypothesis["required_metrics"]
    if not isinstance(required_metrics, list) or not required_metrics or any(metric not in METRICS for metric in required_metrics):
        raise SchemaError("INVALID_REQUIRED_METRIC")
    if hypothesis["rollback"] != "DISCARD_UNINSTALLED_CANDIDATE":
        raise SchemaError("FIXED_ROLLBACK_REQUIRED")
    candidate = {
        "schema": "restricted-candidate/v1",
        "status": "UNVALIDATED",
        "validation_status": "UNVALIDATED",
        "observation": "OBSERVED_TRACE_PATTERN",
        "analysis_run_ids": sorted(run_ids),
        "evidence_refs": sorted(evidence_refs),
        "evidence_metrics": sorted(normalized_metrics, key=lambda item: item["metric"]),
        "measured_magnitude": _validate_magnitude(hypothesis["measured_magnitude"]),
        "proposed_cause": {"label": "HYPOTHESIZED", "code": "HYPOTHESIZED_CONTRIBUTOR"},
        "intervention": intervention,
        "token_saving_mechanism": mechanism,
        "quality_risks": sorted(set(risks)),
        "risk_exposing_tasks": sorted(risk_tasks),
        "required_metrics": sorted(set(required_metrics)),
        "rollback": "DISCARD_UNINSTALLED_CANDIDATE",
    }
    candidate["sha256"] = hashlib.sha256(canonical_json(candidate)).hexdigest()
    return candidate


def validate_candidate_metadata(value, manifest):
    """Apply the hypothesis validator to an already canonical candidate."""
    _exact_keys(value, CANDIDATE_METADATA_FIELDS, ("sha256",))
    if (
        value["schema"] != "restricted-candidate/v1"
        or value["status"] != "UNVALIDATED"
        or value["validation_status"] != "UNVALIDATED"
        or value["observation"] != "OBSERVED_TRACE_PATTERN"
        or value["proposed_cause"] != {"label": "HYPOTHESIZED", "code": "HYPOTHESIZED_CONTRIBUTOR"}
    ):
        raise SchemaError("INVALID_CANDIDATE_METADATA")
    hypothesis = {
        "observation": {"label": "OBSERVED", "code": "REPEATED_INVOCATION_OBSERVED"},
        "proposed_cause": {"label": "HYPOTHESIZED", "code": "REDUNDANT_WORK"},
    }
    for key in HYPOTHESIS_FIELDS:
        if key not in ("observation", "proposed_cause"):
            hypothesis[key] = copy.deepcopy(value[key])
    normalized = _build_candidate(hypothesis, manifest)
    if normalized.get("status") != "UNVALIDATED":
        raise SchemaError("INSUFFICIENT_GENUINE_SUPPORT")
    if any(value[key] != normalized[key] for key in CANDIDATE_METADATA_FIELDS):
        raise SchemaError("NON_CANONICAL_CANDIDATE_METADATA")
    return normalized
