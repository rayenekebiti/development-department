"""Offline-only CLI for explicitly supplied sanitized canonical records."""
import argparse
import copy
import json
from pathlib import Path
import sys

from optimize.candidates import build_candidate
from optimize.experiments import (
    compare_experiment,
    stage_manifest,
    validate_candidate_support,
    write_staged_artifacts,
)
from optimize.manifests import consume_holdout, freeze_manifest
from optimize.schemas import (
    CAMPAIGN_BUDGET_DIMENSIONS,
    SchemaError,
    _budget_values,
    load_json_object,
    validate_run_record,
)


def _read_object(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise SchemaError("INPUT_FILE_UNREADABLE") from None
    return load_json_object(text)


def _parser():
    parser = argparse.ArgumentParser(
        description=(
            "Compare explicitly supplied sanitized offline-run/v1 and offline-token-usage/v1 records. "
            "No model, subprocess campaign, network, installation, or promotion is performed."
        )
    )
    parser.add_argument("--manifest", required=True, help="unfrozen offline-efficiency-manifest/v1 JSON object")
    parser.add_argument("--hypothesis", help="optional trace-supported hypothesis used to build the one candidate")
    for split in ("analysis", "development", "holdout"):
        parser.add_argument("--%s-run" % split, action="append", default=[], metavar="JSON")
        parser.add_argument("--%s-usage" % split, action="append", default=[], metavar="JSON")
    parser.add_argument(
        "--real-campaign", "--execute-real", action="store_true",
        help="request a real campaign; prints budgets and fails because execution is not implemented",
    )
    parser.add_argument("--operator-confirmed", action="store_true", help="explicit future-campaign confirmation; never enables execution")
    return parser


def _budget_summary(manifest):
    budgets = manifest.get("campaign_budgets")
    if not isinstance(budgets, dict):
        raise SchemaError("CAMPAIGN_BUDGETS_REQUIRED")
    return {
        "mode": "REAL_CAMPAIGN_NOT_IMPLEMENTED",
        "budgets": _budget_values(budgets, CAMPAIGN_BUDGET_DIMENSIONS),
        "operator_confirmation": "REQUIRED_BEFORE_ANY_FUTURE_CAMPAIGN",
    }


def _records(paths, split):
    records = [validate_run_record(_read_object(path)) for path in paths]
    if any(record["split"] != split for record in records):
        raise SchemaError("INPUT_SPLIT_MISMATCH")
    return records


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        manifest = _read_object(args.manifest)
        if args.real_campaign:
            print(json.dumps(_budget_summary(manifest), sort_keys=True))
            if not args.operator_confirmed:
                raise SchemaError("REAL_CAMPAIGN_CONFIRMATION_REQUIRED")
            raise SchemaError("REAL_CAMPAIGN_NOT_IMPLEMENTED")
        if args.operator_confirmed:
            raise SchemaError("OPERATOR_CONFIRMATION_DOES_NOT_ENABLE_EXECUTION")

        # Analysis/development are the only records opened before candidate freezing.
        runs = _records(args.analysis_run, "analysis") + _records(args.development_run, "development")
        usage = [_read_object(path) for path in args.analysis_usage + args.development_usage]
        if args.hypothesis:
            candidate_context = copy.deepcopy(manifest)
            candidate_context.pop("schema", None)
            manifest["candidate"] = build_candidate(_read_object(args.hypothesis), candidate_context)
        # Support is validated before freezing or consuming the global holdout.
        validate_candidate_support(manifest, runs, usage)
        run_id = manifest.get("experiment_id")
        frozen, destination = stage_manifest(manifest, run_id)

        # The write-once ledger now binds both hashes. Only this stage opens holdout.
        runs.extend(_records(args.holdout_run, "holdout"))
        usage.extend(_read_object(path) for path in args.holdout_usage)
        report = compare_experiment(frozen, runs, usage)
        write_staged_artifacts(report, destination)
        print(json.dumps({
            "experiment_id": report["experiment_id"],
            "verdict": report["verdict"],
            "gates": {name: gate["status"] for name, gate in report["gates"].items()},
            "promotion": report["promotion"],
            "real_campaign_execution": "NOT_IMPLEMENTED",
        }, sort_keys=True))
        return 0
    except SchemaError as error:
        print(str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
