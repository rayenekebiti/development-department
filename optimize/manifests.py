"""Frozen configuration, disjoint splits, controlled deltas, and holdout use."""
import copy
import hashlib
import os
from pathlib import Path
import re

from optimize.candidates import INTERVENTION_CLASSES, PARAMETER_KEYS, _validate_intervention
from optimize.schemas import (
    BUDGET_DIMENSIONS,
    CAMPAIGN_BUDGET_DIMENSIONS,
    PRICE_FIELDS,
    RUN_SCHEMA,
    SPLITS,
    TOKEN_SCHEMA,
    SchemaError,
    _budget_values,
    _exact_keys,
    _id_list,
    _identifier,
    _integer,
    _safe_string,
    canonical_json,
    decimal_string,
    load_json_object,
    validate_run_record,
)


HEX_40 = re.compile(r"^[0-9a-f]{40}$")
HEX_64 = re.compile(r"^[0-9a-f]{64}$")
MANIFEST_SCHEMA = "offline-efficiency-manifest/v1"
REQUIRED_ROLES = (
    "team-lead", "auth-payments", "code-reviewer", "security-reviewer", "verification", "finalization",
)
MANIFEST_FIELDS = (
    "schema", "experiment_id", "config_version", "base_commit", "agent_sha256", "settings_sha256",
    "agents", "routing", "skills", "tools", "verification", "dataset", "token_accounting",
    "campaign_budgets", "run_budgets", "thresholds", "gate_policy", "execution", "candidate",
)
MANIFEST_OPTIONAL = (
    "routing_policies", "conditions", "handoff_policies", "context_sections", "retrieval_policies",
    "retry_policies", "cache_policies", "arm", "run_ids", "started_at", "finished_at", "created_at",
    "frozen_at", "source_sha256", "manifest_sha256",
)
CANDIDATE_FIELDS = (
    "schema", "status", "validation_status", "observation", "analysis_run_ids", "evidence_refs",
    "evidence_metrics", "measured_magnitude", "proposed_cause", "intervention",
    "token_saving_mechanism", "quality_risks", "risk_exposing_tasks", "required_metrics", "rollback",
    "sha256", "candidate",
)


def _hash(value):
    if not isinstance(value, str) or not HEX_64.fullmatch(value):
        raise SchemaError("INVALID_SHA256")
    return value


def _versioned(value, keys=("version", "sha256"), optional=()):
    _exact_keys(value, keys, optional)
    result = {}
    for key in keys:
        if key.endswith("sha256"):
            result[key] = _hash(value[key])
        elif key == "required":
            if not isinstance(value[key], bool):
                raise SchemaError("INVALID_REQUIRED_FLAG")
            result[key] = value[key]
        else:
            result[key] = _identifier(value[key])
    return result


def _validate_skill(value):
    _exact_keys(value, ("skill_id", "version", "sha256", "required"), ("enabled",))
    if not isinstance(value["required"], bool) or ("enabled" in value and not isinstance(value["enabled"], bool)):
        raise SchemaError("INVALID_SKILL_DECLARATION")
    result = _versioned(value, ("skill_id", "version", "sha256"), ("required", "enabled"))
    result["required"] = value["required"]
    if "enabled" in value:
        result["enabled"] = value["enabled"]
    return result


def _validate_tool(value):
    return _versioned(value, ("tool_id", "version", "sha256"))


def _validate_role(value):
    required = (
        "model_id", "effort", "max_turns", "min_turns", "skills", "tools", "required_skills",
        "required_tools", "allowed_models", "allowed_efforts", "model_floor", "effort_floor",
        "verbosity_floor", "agent_sha256", "settings_sha256",
    )
    _exact_keys(value, required, ("protected", "verbosity"))
    result = {
        "model_id": _identifier(value["model_id"]),
        "effort": _identifier(value["effort"]),
        "max_turns": _integer(value["max_turns"]),
        "min_turns": _integer(value["min_turns"]),
        "required_skills": _id_list(value["required_skills"]),
        "required_tools": _id_list(value["required_tools"]),
        "allowed_models": _id_list(value["allowed_models"]),
        "allowed_efforts": _id_list(value["allowed_efforts"]),
        "model_floor": _identifier(value["model_floor"]),
        "effort_floor": _identifier(value["effort_floor"]),
        "verbosity_floor": value["verbosity_floor"],
        "agent_sha256": _hash(value["agent_sha256"]),
        "settings_sha256": _hash(value["settings_sha256"]),
    }
    if result["min_turns"] > result["max_turns"] or result["min_turns"] < 1:
        raise SchemaError("INVALID_ROLE_TURN_FLOOR")
    if result["verbosity_floor"] not in ("concise", "standard", "detailed"):
        raise SchemaError("INVALID_VERBOSITY_FLOOR")
    if result["model_id"] not in result["allowed_models"] or result["effort"] not in result["allowed_efforts"]:
        raise SchemaError("ROLE_VALUE_NOT_DECLARED")
    if not isinstance(value["skills"], list) or not isinstance(value["tools"], list):
        raise SchemaError("ROLE_SKILLS_TOOLS_REQUIRED")
    result["skills"] = [_validate_skill(item) for item in value["skills"]]
    result["tools"] = [_validate_tool(item) for item in value["tools"]]
    if not set(result["required_skills"]) <= {item["skill_id"] for item in result["skills"]}:
        raise SchemaError("REQUIRED_SKILL_NOT_DECLARED")
    if not set(result["required_tools"]) <= {item["tool_id"] for item in result["tools"]}:
        raise SchemaError("REQUIRED_TOOL_NOT_DECLARED")
    if "protected" in value:
        if not isinstance(value["protected"], bool):
            raise SchemaError("INVALID_ROLE_PROTECTION")
        result["protected"] = value["protected"]
    if "verbosity" in value:
        if value["verbosity"] not in ("concise", "standard", "detailed"):
            raise SchemaError("INVALID_ROLE_VERBOSITY")
        result["verbosity"] = value["verbosity"]
    return result


def _validate_policy_map(value, kind):
    if not isinstance(value, dict):
        raise SchemaError("POLICY_MAP_REQUIRED")
    result = {}
    for policy_id, policy in value.items():
        _identifier(policy_id)
        if not isinstance(policy, dict):
            raise SchemaError("POLICY_OBJECT_REQUIRED")
        # Policy declarations are configuration, not candidate-supplied free-form
        # prompts or code. Their operational values remain fixed typed fields.
        allowed = {
            "version", "sha256", "protected", "enabled", "required", "category", "current",
            "min_delegations", "max_delegations", "min_results", "max_results", "min_retries",
            "max_retries", "allowed_escalation_models", "allows_verification_bypass",
            "allows_security_review_bypass", "allows_ci_bypass", "allows_test_bypass",
        }
        if set(policy) - allowed:
            raise SchemaError("UNKNOWN_POLICY_FIELD")
        normalized = copy.deepcopy(policy)
        for key, item in normalized.items():
            if key == "sha256":
                _hash(item)
            elif key in ("version", "category"):
                _identifier(item)
            elif key in ("protected", "enabled", "required") or key.startswith("allows_"):
                if not isinstance(item, bool):
                    raise SchemaError("INVALID_POLICY_FLAG")
            elif key.startswith(("min_", "max_")) or key == "current":
                _integer(item)
            elif key == "allowed_escalation_models":
                _id_list(item)
        result[policy_id] = normalized
    return result


def _validate_dataset(value):
    required = (
        "version", "sha256", "split_version", "split_sha256", "task_version", "task_sha256",
        "equivalence_version", "equivalence_sha256", "evaluator_sha256", "test_sha256", "splits",
    )
    _exact_keys(value, required)
    result = {
        "version": _identifier(value["version"]),
        "sha256": _hash(value["sha256"]),
    }
    for key in ("split_version", "task_version", "equivalence_version"):
        result[key] = _identifier(value[key])
    for key in ("split_sha256", "task_sha256", "equivalence_sha256", "evaluator_sha256", "test_sha256"):
        result[key] = _hash(value[key])
    splits = value["splits"]
    _exact_keys(splits, SPLITS)
    result["splits"] = {}
    seen_runs = {}
    seen_tasks = {}
    for split in SPLITS:
        _exact_keys(splits[split], ("run_ids", "task_ids"))
        run_ids = _id_list(splits[split]["run_ids"])
        task_ids = _id_list(splits[split]["task_ids"])
        for run_id in run_ids:
            if run_id in seen_runs:
                raise SchemaError("CROSS_SPLIT_RUN_ID")
            seen_runs[run_id] = split
        for task_id in task_ids:
            if task_id in seen_tasks:
                raise SchemaError("CROSS_SPLIT_TASK_ID")
            seen_tasks[task_id] = split
        result["splits"][split] = {"run_ids": sorted(run_ids), "task_ids": sorted(task_ids)}
    return result


def _validate_candidate(value):
    if not isinstance(value, dict) or "intervention" not in value or "validation_status" not in value:
        raise SchemaError("CANDIDATE_DECLARATION_REQUIRED")
    if set(value) - set(CANDIDATE_FIELDS):
        raise SchemaError("UNKNOWN_CANDIDATE_FIELD")
    if value["validation_status"] != "UNVALIDATED" or value.get("status", "UNVALIDATED") != "UNVALIDATED":
        raise SchemaError("FROZEN_CANDIDATE_MUST_BE_UNVALIDATED")
    result = copy.deepcopy(value)
    intervention = value["intervention"]
    _exact_keys(intervention, ("class", "parameters"))
    if intervention["class"] not in INTERVENTION_CLASSES:
        raise SchemaError("UNSUPPORTED_INTERVENTION_CLASS")
    _exact_keys(intervention["parameters"], PARAMETER_KEYS[intervention["class"]])
    if "sha256" in result:
        supplied = _hash(result.pop("sha256"))
    else:
        supplied = None
    digest = hashlib.sha256(canonical_json(result)).hexdigest()
    if supplied is not None and supplied != digest:
        raise SchemaError("CANDIDATE_HASH_MISMATCH")
    result["sha256"] = digest
    return result


def _validate_manifest(value):
    _exact_keys(value, MANIFEST_FIELDS, MANIFEST_OPTIONAL)
    if value["schema"] != MANIFEST_SCHEMA:
        raise SchemaError("INCOMPATIBLE_MANIFEST_SCHEMA")
    result = {
        "schema": MANIFEST_SCHEMA,
        "experiment_id": _identifier(value["experiment_id"]),
        "config_version": _identifier(value["config_version"]),
        "base_commit": value["base_commit"],
        "agent_sha256": _hash(value["agent_sha256"]),
        "settings_sha256": _hash(value["settings_sha256"]),
    }
    if not isinstance(result["base_commit"], str) or not HEX_40.fullmatch(result["base_commit"]):
        raise SchemaError("INVALID_COMMIT")
    if not isinstance(value["agents"], dict) or not set(REQUIRED_ROLES) <= set(value["agents"]):
        raise SchemaError("REQUIRED_ROLE_MISSING")
    result["agents"] = {}
    for role, configuration in value["agents"].items():
        result["agents"][_identifier(role)] = _validate_role(configuration)
    # Routing's policy map is validated separately without discarding its envelope.
    result["routing"] = _versioned(value["routing"], ("version", "sha256"), ("policies",))
    if set(value["routing"]) != {"version", "sha256", "policies"}:
        raise SchemaError("INVALID_ROUTING_DECLARATION")
    result["routing"]["policies"] = _validate_policy_map(value["routing"]["policies"], "routing")
    for key in ("skills", "tools"):
        if not isinstance(value[key], dict):
            raise SchemaError("VERSIONED_CAPABILITY_MAP_REQUIRED")
        result[key] = {}
        for capability_id, declaration in value[key].items():
            result[key][_identifier(capability_id)] = _versioned(declaration)
    _exact_keys(value["verification"], ("version", "runner_sha256"))
    result["verification"] = {
        "version": _safe_string(value["verification"]["version"]),
        "runner_sha256": _hash(value["verification"]["runner_sha256"]),
    }
    if result["verification"]["version"] != "verification/v1":
        raise SchemaError("INCOMPATIBLE_VERIFICATION_VERSION")
    result["dataset"] = _validate_dataset(value["dataset"])
    token = value["token_accounting"]
    _exact_keys(token, ("schema_version", "accounting_version", "pricing_version", "currency", "prices"))
    if token["schema_version"] != TOKEN_SCHEMA:
        raise SchemaError("INCOMPATIBLE_TOKEN_SCHEMA")
    result["token_accounting"] = {
        "schema_version": TOKEN_SCHEMA,
        "accounting_version": _identifier(token["accounting_version"]),
        "pricing_version": _identifier(token["pricing_version"]),
        "currency": _identifier(token["currency"]),
        "prices": {},
    }
    _exact_keys(token["prices"], PRICE_FIELDS)
    for key in PRICE_FIELDS:
        result["token_accounting"]["prices"][key] = decimal_string(token["prices"][key])
    result["campaign_budgets"] = _budget_values(value["campaign_budgets"], CAMPAIGN_BUDGET_DIMENSIONS)
    result["run_budgets"] = _budget_values(value["run_budgets"], BUDGET_DIMENSIONS, ("cost",))
    thresholds = value["thresholds"]
    _exact_keys(thresholds, (
        "min_tasks", "min_repeats", "min_accepted_observations", "efficiency_threshold",
        "quality_threshold", "completeness_threshold", "reliability_threshold",
    ))
    result["thresholds"] = {}
    for key, item in thresholds.items():
        result["thresholds"][key] = _integer(item) if key.startswith("min_") else decimal_string(item)
    gates = value["gate_policy"]
    gate_names = ("safety", "verification", "ci", "quality", "completeness", "reliability", "efficiency")
    _exact_keys(gates, gate_names)
    if any(gates[name] != "REQUIRED" for name in gate_names):
        raise SchemaError("GATE_POLICY_CANNOT_BE_WEAKENED")
    result["gate_policy"] = copy.deepcopy(gates)
    execution = value["execution"]
    _exact_keys(execution, (
        "sandbox", "permissions", "network", "session", "worktree", "timeout_seconds", "parallelism", "ci",
    ))
    if execution["network"] is not False or execution["sandbox"] != "offline-only":
        raise SchemaError("OFFLINE_EXECUTION_REQUIRED")
    result["execution"] = {
        "sandbox": "offline-only",
        "permissions": _id_list(execution["permissions"]),
        "network": False,
        "session": _identifier(execution["session"]),
        "worktree": _identifier(execution["worktree"]),
        "timeout_seconds": _integer(execution["timeout_seconds"]),
        "parallelism": _integer(execution["parallelism"]),
        "ci": _versioned(execution["ci"], ("required", "version", "sha256")),
    }
    if not isinstance(execution["ci"]["required"], bool):
        raise SchemaError("INVALID_CI_REQUIREMENT")
    if result["execution"]["parallelism"] < 1 or result["execution"]["timeout_seconds"] < 1:
        raise SchemaError("INVALID_EXECUTION_LIMIT")
    result["candidate"] = _validate_candidate(value["candidate"])
    for key in ("routing_policies", "conditions", "handoff_policies", "context_sections", "retrieval_policies", "retry_policies", "cache_policies"):
        if key in value:
            result[key] = _validate_policy_map(value[key], key)
    declaration_only = set(value["candidate"]) <= {
        "intervention", "validation_status", "status", "sha256",
    }
    intervention = result["candidate"]["intervention"]
    if (
        declaration_only and intervention["class"] == "conditional_invocation"
        and "conditions" not in result
    ):
        # A declaration-only fixture describes one ordinary enabled condition;
        # materialize that declaration so normal semantic/safety checks still run.
        condition_id = _identifier(intervention["parameters"]["condition_id"])
        result["conditions"] = {
            condition_id: {"enabled": True, "protected": False, "category": "general"},
        }
    result["candidate"]["intervention"] = _validate_intervention(intervention, result)
    for key in ("arm",):
        if key in value:
            result[key] = _identifier(value[key])
    if "run_ids" in value:
        result["run_ids"] = _id_list(value["run_ids"])
    for key in ("started_at", "finished_at", "created_at", "frozen_at"):
        if key in value:
            result[key] = _safe_string(value[key])
    # Input-supplied aggregate hashes are never trusted; freeze recomputes them.
    return result


def _check_destination(path):
    path = Path(path)
    if ".." in path.parts:
        raise SchemaError("PATH_TRAVERSAL_REJECTED")
    parent = path.parent
    if not parent.exists() or not parent.is_dir() or parent.is_symlink():
        raise SchemaError("UNSAFE_DESTINATION_PARENT")
    current = parent
    while True:
        if current.is_symlink():
            raise SchemaError("SYMLINK_DESTINATION_REJECTED")
        if current.parent == current:
            break
        current = current.parent
    if os.path.lexists(path):
        raise SchemaError("WRITE_ONCE_DESTINATION_EXISTS")
    return path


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


def freeze_manifest(value, destination):
    if not isinstance(value, dict):
        raise SchemaError("MANIFEST_OBJECT_REQUIRED")
    path = _check_destination(destination)
    source_sha256 = hashlib.sha256(canonical_json(value)).hexdigest()
    result = _validate_manifest(value)
    result["source_sha256"] = source_sha256
    result["manifest_sha256"] = hashlib.sha256(canonical_json(result)).hexdigest()
    encoded = canonical_json(result)
    _exclusive_write(path, encoded)
    return result


def validate_splits(records):
    if not isinstance(records, list) or not records:
        raise SchemaError("SPLIT_RECORDS_REQUIRED")
    runs = [validate_run_record(record) for record in records]
    seen_run = None
    split_runs = {split: set() for split in SPLITS}
    split_tasks = {split: set() for split in SPLITS}
    all_runs = set()
    for run in runs:
        run_id = run["run_id"]
        if run_id in all_runs:
            raise SchemaError("DUPLICATE_RUN_ID")
        all_runs.add(run_id)
        split_runs[run["split"]].add(run_id)
        split_tasks[run["split"]].add(run["task_id"])
    task_owner = {}
    for split in SPLITS:
        for task_id in split_tasks[split]:
            if task_id in task_owner:
                raise SchemaError("CROSS_SPLIT_TASK_ID")
            task_owner[task_id] = split
    return {
        **{
            split: {"run_ids": sorted(split_runs[split]), "task_ids": sorted(split_tasks[split])}
            for split in SPLITS
        },
        "candidate_access": ["analysis", "development"],
        "holdout_access": "BLOCKED_UNTIL_CONSUMPTION",
    }


def consume_holdout(ledger, experiment_id, candidate_hash, manifest_hash=None):
    path = _check_destination(ledger)
    experiment_id = _identifier(experiment_id)
    candidate_hash = _hash(candidate_hash)
    if manifest_hash is None:
        raise SchemaError("FROZEN_MANIFEST_HASH_REQUIRED")
    manifest_hash = _hash(manifest_hash)
    entry = {
        "experiment_id": experiment_id,
        "candidate_hash": candidate_hash,
        "manifest_hash": manifest_hash,
        "status": "CONSUMED",
    }
    value = {"schema": "holdout-ledger/v1", "consumptions": [entry]}
    _exclusive_write(path, canonical_json(value))
    return entry


def _differences(control, candidate, path=()):
    if type(control) is not type(candidate):
        return [(path, control, candidate)]
    if isinstance(control, dict):
        differences = []
        for key in sorted(set(control) | set(candidate)):
            if key not in control or key not in candidate:
                differences.append((path + (key,), control.get(key), candidate.get(key)))
            else:
                differences.extend(_differences(control[key], candidate[key], path + (key,)))
        return differences
    if isinstance(control, list):
        if control == candidate:
            return []
        return [(path, control, candidate)]
    return [] if control == candidate else [(path, control, candidate)]


def validate_controlled_compare(control, candidate, declared_intervention=None):
    if not isinstance(control, dict) or not isinstance(candidate, dict):
        raise SchemaError("CONTROLLED_MANIFESTS_REQUIRED")
    declaration = declared_intervention
    if declaration is None:
        declaration = candidate.get("candidate", {}).get("intervention")
    if not isinstance(declaration, dict):
        raise SchemaError("DECLARED_INTERVENTION_REQUIRED")
    candidate_declaration = candidate.get("candidate", {}).get("intervention")
    if candidate_declaration != declaration:
        raise SchemaError("UNDECLARED_CANDIDATE_DELTA")
    differences = _differences(control, candidate)
    allowed = []
    metadata = {
        "arm", "run_id", "run_ids", "started_at", "finished_at", "created_at", "frozen_at",
        "manifest_sha256", "source_sha256",
    }
    name = declaration.get("class")
    parameters = declaration.get("parameters", {})
    for path, _before, after in differences:
        if not path:
            raise SchemaError("UNCONTROLLED_DIFFERENCE")
        if len(path) == 1 and path[0] in metadata:
            allowed.append(".".join(path))
            continue
        if path[0] == "candidate":
            if len(path) > 1 and path[1] in ("intervention", "sha256"):
                allowed.append(".".join(path))
                continue
            raise SchemaError("UNCONTROLLED_CANDIDATE_METADATA_DIFFERENCE")
        derived = False
        if name == "model_selection" and path == ("agents", parameters.get("role"), "model_id"):
            derived = after == parameters.get("model_id")
        elif name == "reasoning_effort" and path == ("agents", parameters.get("role"), "effort"):
            derived = after == parameters.get("effort")
        elif name == "skill_loading" and path[:3] == ("agents", parameters.get("role"), "skills"):
            derived = True
        elif name == "verbosity" and path == ("agents", parameters.get("role"), "verbosity"):
            derived = after == parameters.get("level")
        elif name == "routing_conditions" and path == ("routing", "active_policy_id"):
            derived = after == parameters.get("routing_policy_id")
        if not derived:
            raise SchemaError("UNCONTROLLED_DIFFERENCE")
        allowed.append(".".join(path))
    return {"valid": True, "declared_intervention": copy.deepcopy(declaration), "allowed_differences": sorted(allowed)}


# Descriptive alias for callers that prefer an explicit manifest name.
compare_manifests = validate_controlled_compare
