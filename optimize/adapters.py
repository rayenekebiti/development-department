"""Sanitized adapters at the canonical verification and token boundaries."""
import copy
import re

from optimize.schemas import (
    SchemaError,
    _exact_keys,
    _identifier,
    _integer,
    _safe_string,
    load_json_object,
    missing,
    validate_token_usage,
)


OMITTED_FIELDS = ["command", "cwd", "root", "output_tail", "repository_identity", "urls"]
CHECK_FIELDS = (
    "version", "record_type", "id", "kind", "command", "cwd", "started_at", "finished_at",
    "duration_ms", "command_exit_code", "exit_code", "worktree_changed", "output_tail",
    "root", "head", "tree_hash", "clean",
)
FINAL_FIELDS = (
    "version", "record_type", "id", "created_at", "evidence", "ci_required", "ci",
    "root", "head", "tree_hash", "clean",
)
HEX_32 = re.compile(r"^[0-9a-f]{32}$")
HEX_40 = re.compile(r"^[0-9a-f]{40}$")
HEX_64 = re.compile(r"^[0-9a-f]{64}$")


def _sensitive_string(value):
    if not isinstance(value, str):
        raise SchemaError("INVALID_VERIFICATION_RECORD")


def _exit_code(value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaError("INVALID_VERIFICATION_EXIT_CODE")
    return value


def _identity(value):
    if (
        not isinstance(value, str) or not value or len(value) > 256
        or "://" in value or value.lower().startswith(("www.", "data:"))
        or "\x00" in value
    ):
        raise SchemaError("INVALID_VERIFICATION_IDENTITY")
    return value


def _hex_identity(value, pattern):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise SchemaError("INVALID_VERIFICATION_IDENTITY")
    return value


def _verification_id(value):
    return _hex_identity(value, HEX_32)


def _commit(value):
    return _hex_identity(value, HEX_40)


def _common(record):
    if record["version"] != 1 or not isinstance(record["version"], int) or isinstance(record["version"], bool):
        raise SchemaError("INCOMPATIBLE_VERIFICATION_VERSION")
    if not isinstance(record["clean"], bool):
        raise SchemaError("INVALID_VERIFICATION_RECORD")
    return {
        "head": _commit(record["head"]),
        "tree_hash": _hex_identity(record["tree_hash"], HEX_64),
        "clean": record["clean"],
    }


def _ci_fragment(value, required, head):
    if value is None:
        return {"required": required, "sha": missing("NOT_RECORDED", "ci_not_recorded"), "status": "UNKNOWN"}
    _exact_keys(value, ("repository", "sha", "verified_at", "check_runs", "combined_status"))
    _sensitive_string(value["repository"])
    _safe_string(value["verified_at"])
    sha = _commit(value["sha"])
    if sha != head:
        raise SchemaError("CI_COMMIT_MISMATCH")
    if value["combined_status"] is not None:
        _identity(value["combined_status"])
    if not isinstance(value["check_runs"], list):
        raise SchemaError("INVALID_CI_RECORD")
    conclusions = []
    for check in value["check_runs"]:
        _exact_keys(check, ("name", "conclusion", "url"))
        _sensitive_string(check["name"])
        _sensitive_string(check["url"])
        if check["conclusion"] is not None and not isinstance(check["conclusion"], str):
            raise SchemaError("INVALID_CI_RECORD")
        conclusions.append(check["conclusion"])
    failed = {"failure", "cancelled", "timed_out", "action_required", "startup_failure"}
    acceptable = {"success", "neutral", "skipped"}
    if value["combined_status"] in ("failure", "error") or any(item in failed for item in conclusions):
        status = "FAIL"
    elif (
        value["combined_status"] == "success" and conclusions
        and all(item in acceptable for item in conclusions)
        and any(item == "success" for item in conclusions)
    ):
        status = "PASS"
    else:
        status = "UNKNOWN"
    return {"required": required, "sha": sha, "status": status}


def verification_to_fragment(record):
    if not isinstance(record, dict):
        raise SchemaError("VERIFICATION_OBJECT_REQUIRED")
    record_type = record.get("record_type")
    if record_type == "check":
        _exact_keys(record, CHECK_FIELDS)
        result = _common(record)
        if record["kind"] not in ("test", "typecheck", "lint", "build", "check"):
            raise SchemaError("INVALID_VERIFICATION_KIND")
        for key in ("command", "cwd", "output_tail", "root"):
            _sensitive_string(record[key])
        if not isinstance(record["worktree_changed"], bool):
            raise SchemaError("INVALID_VERIFICATION_RECORD")
        result.update({
            "schema": "verification-fragment/v1",
            "record_type": "check",
            "evidence_id": _verification_id(record["id"]),
            "kind": record["kind"],
            "started_at": _safe_string(record["started_at"]),
            "finished_at": _safe_string(record["finished_at"]),
            "duration_ms": _integer(record["duration_ms"]),
            "worktree_changed": record["worktree_changed"],
            "outcome": "PASS" if _exit_code(record["exit_code"]) == 0 and not record["worktree_changed"] else "FAIL",
            "ci": {"required": False, "sha": missing("NOT_APPLICABLE", "check_record"), "status": "UNKNOWN"},
        })
        _exit_code(record["command_exit_code"])
    elif record_type == "final":
        _exact_keys(record, FINAL_FIELDS)
        result = _common(record)
        _sensitive_string(record["root"])
        if not isinstance(record["ci_required"], bool):
            raise SchemaError("INVALID_VERIFICATION_RECORD")
        evidence = record["evidence"]
        if not isinstance(evidence, list):
            raise SchemaError("INVALID_VERIFICATION_RECORD")
        evidence_ids = [_verification_id(item) for item in evidence]
        if len(set(evidence_ids)) != len(evidence_ids):
            raise SchemaError("DUPLICATE_EVIDENCE_ID")
        result.update({
            "schema": "verification-fragment/v1",
            "record_type": "final",
            "finalization_id": _identifier(record["id"]),
            "created_at": _safe_string(record["created_at"]),
            "evidence_ids": evidence_ids,
            "outcome": "UNKNOWN",
            "ci": _ci_fragment(record["ci"], record["ci_required"], result["head"]),
        })
    else:
        raise SchemaError("INCOMPATIBLE_VERIFICATION_RECORD_TYPE")
    result["omitted_fields"] = copy.deepcopy(OMITTED_FIELDS)
    result["acceptance_correlation"] = "NOT_ESTABLISHED"
    return result


def canonical_token_usage(text):
    """Validate only ``offline-token-usage/v1``; this is not a provider adapter."""
    return validate_token_usage(load_json_object(text))
