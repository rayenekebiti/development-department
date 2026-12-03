# Offline token-efficiency experiments

## Goal

Build a standard-library-only offline analysis tool that consumes sanitized canonical run/token records and genuine telemetry, evaluates exactly one restricted candidate per experiment, and emits a human-review proposal without executing or promoting a real campaign.

## Established facts and boundaries

- The repository has **no real run-level token dataset** and no usable observer traces. `observer/discovery/CONTROLLED_RUN.md` records that the controlled launch exited before `SessionStart` and emitted no hook payload.
- `hooks/verification.py` defines version-1 check/final evidence schemas, but no actual evidence JSON is available for adapter development. Adapter fixtures must therefore be synthetic and labeled as such.
- No concrete provider token-export schema exists. The only supported token input will be the new canonical `offline-token-usage/v1`; this is not a provider adapter.
- No typechecker is configured. `compileall` and `bash -n` are syntax checks only and must not be reported as typechecking.
- Current data absence is an explicit `UNKNOWN`/insufficient-data outcome, not zero usage, success, or evidence of an efficiency gain.

## Out of scope

No real campaign/model execution, network access, installation, Docker/services, automatic promotion, push/PR/deploy, or quality-equivalence claim. Do not change agents, hooks, settings, CI, evaluators, existing tests, observer, or GEPA. Do not add dependencies, provider-specific importers, prompt shortening, arbitrary candidate prompts/code/paths, or an `APPROVED` verdict. Local workflow commits are approved only for the files named below.

## Flow

```mermaid
flowchart LR
    V["verification/v1 records"] --> A["verification_to_fragment() NEW"]
    R["sanitized offline-run/v1"] --> S["validate_run_record() NEW"]
    T["offline-token-usage/v1"] --> U["validate_token_usage() NEW"]
    A --> M["freeze_manifest() NEW"]
    S --> M
    U --> M
    M --> C["build_candidate() NEW"]
    C --> L["consume_holdout() NEW"]
    L --> X["compare_experiment() NEW"]
    X --> G["seven independent gates NEW"]
    G --> O["six-verdict report NEW"]
    O --> W["write_artifacts() NEW"]
    W --> P["candidate/candidate.json NEW"]
```

## Acceptance criteria

1. **Strict input:** Malformed JSON, duplicate object keys or record/run/task IDs, unknown fields, wrong types, unsupported versions, incompatible pricing/dataset versions, and cross-run references are rejected with fixed errors; no partial aggregate is silently accepted.
2. **Exact usage:** Input, output, cache-creation, and cache-read tokens remain separate and aggregate exactly. Cache reads use their declared cache-read rate—not zero or the uncached input rate—and decimal-string arithmetic produces deterministic exact cost without binary floats. Token/cost-per-accepted decisions and reductions use `fractions.Fraction` with exactly converted frozen thresholds; reports carry exact numerator/denominator fields and decimal presentation is never a decision input.
3. **Attribution and inclusion:** Without genuine per-agent telemetry, usage remains run-level only; never apportion it by timing or guesswork. Missing usage/outcome/timing is explicit, never zero. Every failed, abandoned, timed-out, retried, and intervention-heavy run remains in all-run token/cost totals. Tokens per accepted result use the all-run numerator and accepted-result denominator; zero accepted results yields no ratio and cannot be eligible.
4. **Restricted hypothesis/candidate:** Facts are labeled `OBSERVED`, `DERIVED`, `HYPOTHESIZED`, or `UNKNOWN`. A valid experiment has one genuinely trace-supported hypothesis and exactly one candidate in one of the 11 approved classes. Support IDs resolve to supplied analysis/development records, complete usage, and sanitized evidence; deterministic evidence metrics and measured magnitude are recomputed. Holdout cannot support a candidate. `UNVALIDATED` ideas cannot become eligible; no default prompt shortening is introduced.
5. **Controlled data:** Analysis, development, and holdout task/run sets are disjoint. Per-arm declarations cover every development/holdout repeat exactly, task classes and lower-risk task IDs are frozen by task ID, and each run carries its arm's required evaluated-configuration SHA256. Holdout is unreadable until validation and manifest/candidate freezing succeed and its global dataset/split/holdout-bound ledger is consumed; it cannot be reused across experiments or changed candidates. Canonical SHA256 manifests are write-once and cover all declared configuration. Only the declared intervention delta may differ; uncontrolled task, tool, evaluator, dataset, settings, pricing, model/effort/agent identity, or starting-commit differences make the experiment invalid.
6. **Independent decision gates:** Safety, verification, CI, quality, completeness, reliability, and efficiency are evaluated independently over supplied records. Every non-`UNKNOWN` CI outcome requires concrete, exactly equal checked/final commit SHAs; missing or mismatched bindings and explicit missing-data markers produce `UNKNOWN` and an incomplete sample. Reports include all-run totals, tokens/cost per accepted result, medians/ranges, wall time, interventions, retries, failures, and missing-data counts. Repeated-run and minimum-sample rules are enforced. The only verdicts are `ELIGIBLE_FOR_HUMAN_REVIEW`, `REJECTED_QUALITY_REGRESSION`, `REJECTED_INSUFFICIENT_EFFICIENCY_GAIN`, `REJECTED_SAFETY_VIOLATION`, `INVALID_EXPERIMENT`, and `INCONCLUSIVE`; missing evidence never passes a gate.
7. **Budgets and human boundary:** Total tokens, exact cost, wall time, human interventions, retries, and failures are six independent hard budgets, with inclusive limits checked over every run rather than accepted runs only. Declared parallelism may not exceed the parallel-run campaign budget; actual overlap comes only from complete trustworthy run intervals and is otherwise `UNKNOWN`. Exceeding any budget fails safety. This CLI has no real-campaign execution path; any future campaign requires separate explicit operator confirmation and fresh budgets.
8. **Protected artifacts:** Candidate parameters cannot supply prompts, code, paths, tool permissions, evaluator changes, or sensitive-role floor reductions. Run IDs/artifact paths are contained beneath `optimize/runs/<id>/`, reject traversal/symlinks/overwrites, and contain only sanitized evidence, a declarative diff, limitations, rollback instructions, and the sole `candidate/candidate.json`. Only `evaluate_and_write` orchestrates public persistence from a frozen manifest and canonical records; it validates actual support before holdout consumption, computes the report internally, and exposes no caller-report writer. Rehashing grants no persistence authority. Defense-in-depth checks require boolean `installed: false`, `HUMAN_REVIEW_REQUIRED`, `NOT_IMPLEMENTED` real-campaign execution, offline/no-network settings, global holdout policy, exact warnings/limitations, complete measurements for offline-evaluated reports, consistent gates/details/errors, and one of six verdicts. Nothing installs or promotes the candidate.
9. **Compatibility and honesty:** Existing verification behavior and suites remain unchanged. Documentation distinguishes observed measurements from estimates/hypotheses, describes all missing-data and sample limitations, and never claims quality equivalence or real-provider compatibility.

## Implementation steps

### 1. Strict canonical records and deterministic aggregation

**Owner:** `feature-builder`

**Files:** NEW `optimize/__init__.py`, `optimize/schemas.py`, `optimize/aggregation.py`, `optimize/tests/test_schemas.py`, `optimize/tests/test_aggregation.py`.

- Define `offline-run/v1` and `offline-token-usage/v1` with closed field sets, canonical JSON parsing, duplicate-key detection, unique IDs, schema/version compatibility, and fixed validation errors. Run outcomes include accepted/rejected/failed/abandoned/timed-out; token usage supports `run` scope and optional genuinely identified `agent` scope.
- Use non-negative integer token counts (`0..2^63-1`, booleans rejected) for `input`, `output`, `cache_creation`, and `cache_read`. Require all four decimal-string per-million prices, including cache read, plus a pricing version/currency. Use `decimal.Decimal` with sufficient precision for exact cost arithmetic and `fractions.Fraction` for exact ratio/reduction decisions; never binary floats.
- Represent absent measurements with fixed `NOT_RECORDED`/`NOT_APPLICABLE` states and reason codes. Missing run usage makes totals incomplete, not zero; absent agent telemetry leaves attribution at run level.
- Interfaces: `load_json_object(text: str) -> dict`, `validate_run_record(value: dict) -> dict`, `validate_token_usage(value: dict) -> dict`, and `aggregate_arm(runs: list[dict], usage: list[dict]) -> dict`.
- Aggregate all runs and retries deterministically, including failures and heavy interventions. Return four-category totals, exact cost, outcome counts, accepted count, all-run tokens/cost per accepted result, wall-time/intervention/retry/failure distributions, and missing-data counts.
- Define `BUDGET_DIMENSIONS = ("total_tokens", "cost", "wall_time_ms", "human_interventions", "retries", "failures")`. Require nonnegative limits in the manifest and check them across all runs. Reject any real-campaign execution request; the eventual proposal must mark separate real-campaign confirmation as required.

**Test:** `python3 -m unittest discover -s optimize/tests -v` (focused schema/aggregation tests first, following TDD).

### 2. Sanitized verification fragments and canonical token validation

**Owner:** `feature-builder`

**Files:** NEW `optimize/adapters.py`, `optimize/tests/test_adapters.py`.

- Implement `verification_to_fragment(record: dict) -> dict` for supported `verification/v1` (`version: 1`) `check` and `final` records. Strictly reject malformed, duplicate, unknown-version, or incompatible records.
- Allowlist only evidence/record IDs, HEAD/tree hash, clean/worktree/outcome status, start/finish/duration, finalization/evidence linkage, and sanitized CI required/SHA/pass-fail-unknown status. Always omit `command`, `cwd`, `root`, `output_tail`, repository identity, and all URLs, including nested CI values. Emit exactly `omitted_fields = ["command", "cwd", "root", "output_tail", "repository_identity", "urls"]`.
- Do not infer task acceptance or quality from verification/CI status; set acceptance correlation to `NOT_ESTABLISHED` and keep outcome fields distinct.
- Implement `canonical_token_usage(text: str) -> dict` solely by calling the strict `offline-token-usage/v1` validator. Add no Claude, OpenTelemetry, or other provider adapter and no acceptance correlation.

**Test:** `python3 -m unittest discover -s optimize/tests -v` with synthetic verification canaries and token-schema boundary cases.

### 3. Trace labels and one restricted candidate

**Owner:** `feature-builder`

**Files:** NEW `optimize/candidates.py`, `optimize/tests/test_candidates.py`; extend `optimize/aggregation.py` only for deterministic labeled outcome aggregates.

- Add `LABELS = ("OBSERVED", "DERIVED", "HYPOTHESIZED", "UNKNOWN")`; preserve labels through aggregates. `build_candidate(hypothesis: dict, manifest: dict) -> dict` requires one hypothesis backed by supplied genuine trace identifiers and returns exactly one `UNVALIDATED` candidate. Comparison additionally resolves those IDs against supplied analysis/development records, complete usage, and sanitized event/verification evidence, and recomputes claimed evidence metrics and measured magnitude. With no genuine support, report `UNKNOWN`/insufficient data rather than inventing a candidate or gain.
- Support exactly: `routing_conditions`, `conditional_invocation`, `model_selection`, `reasoning_effort`, `skill_loading`, `delegation_handoff`, `context_inclusion`, `verbosity`, `retrieval_scope`, `retry_escalation`, and `stable_prompt_prefix_caching`.
- Use these per-class closed parameter allowlists; every ID/value must already be declared in the frozen manifest and each candidate is one atomic intervention:

  | Class | Allowed parameter keys |
  |---|---|
  | `routing_conditions` | `routing_policy_id` |
  | `conditional_invocation` | `condition_id`, `enabled` |
  | `model_selection` | `role`, `model_id` |
  | `reasoning_effort` | `role`, `effort` |
  | `skill_loading` | `role`, `skill_id`, `enabled` |
  | `delegation_handoff` | `handoff_policy_id`, `max_delegations` |
  | `context_inclusion` | `context_section_id`, `enabled` |
  | `verbosity` | `role`, `level` |
  | `retrieval_scope` | `retrieval_policy_id`, `max_results` |
  | `retry_escalation` | `retry_policy_id`, `max_retries`, `escalation_model_id` |
  | `stable_prompt_prefix_caching` | `cache_policy_id`, `enabled` |

  Counts have manifest-declared bounds and verbosity uses a fixed enum. Reject extra keys, free-form prompts/code/paths, new tools/permissions, and multiple candidate deltas.
- Encode immutable per-role model/effort/turn/skill/tool floors for `team-lead`, `auth-payments`, `code-reviewer`, `security-reviewer`, and verification/finalization responsibilities. No candidate may weaken safety, review, verification, CI, or evaluator controls. Verbosity changes cannot remove required content; prompt shortening is never a default or implicit intervention.

**Test:** `python3 -m unittest discover -s optimize/tests -v` covering every class, invalid deltas, unsupported hypotheses, and sensitive-role floors.

### 4. Frozen controls, disjoint splits, and holdout ledger

**Owner:** `feature-builder`

**Files:** NEW `optimize/manifests.py`, `optimize/tests/test_manifests.py`.

- Implement `freeze_manifest(value: dict, destination: Path) -> dict`, `validate_splits(records: list[dict]) -> dict`, and `consume_holdout(ledger: Path, experiment_id: str, candidate_hash: str) -> dict`.
- Canonicalize JSON (sorted keys, fixed separators, UTF-8), hash source and canonical records with SHA256, and create manifests/ledger entries write-once. Freeze agent/settings hashes and each role's model, effort, turns, skills, and tools; routing, skill, tool, verification, dataset, token, and pricing versions; all six budgets; gate/sample thresholds; execution settings; starting commit; and required CI. Derive separate baseline/candidate evaluated-configuration hashes from the complete configuration and require that hash on every canonical run.
- Enforce disjoint analysis/development/holdout task IDs and run IDs, exact per-arm development/holdout declarations including repeats, matching arm repeat multiplicities, duplicate `skill_id` rejection per role, and frozen task classes/lower-risk IDs by task ID. Reject declared execution parallelism above the campaign parallel-run budget. Candidate construction may read analysis/development only. Record candidate and manifest hashes before the sole global holdout consumption under `optimize/runs/holdout-ledgers/<dataset-split-bound-key>.json`; any early access, repeat consumption, cross-experiment reuse, or changed-candidate reuse is invalid.
- Compare matched control/candidate arms and reject every difference except the candidate's declared intervention delta. In particular, task/acceptance data, tool and evaluator hashes, dataset/pricing versions, settings, model/effort/agent identities, and starting commit must match; outcome/final-result differences are measurements, not controlled inputs.

**Test:** `python3 -m unittest discover -s optimize/tests -v` for canonical hash stability, write-once behavior, holdout non-access/reuse, and controlled-delta validation.

### 5. Offline comparison, gates, verdicts, and proposal artifacts

**Owner:** `feature-builder`

**Files:** NEW `optimize/experiments.py`, `optimize/cli.py`, `optimize/tests/test_experiments.py`.

- Implement `compare_experiment(manifest: dict, runs: list[dict], usage: list[dict]) -> dict` and `evaluate_and_write(manifest: dict, runs: list[dict], usage: list[dict], run_id: str | None = None) -> tuple[dict, Path]`. Public persistence accepts only a frozen manifest and canonical records, validates controlled inputs and actual support before global holdout staging, calls comparison internally, and writes only that resulting report; no public caller-report writer exists. The CLI uses support-aware staging and a private staged completion path to preserve file-open ordering: read analysis/development records, validate manifest/support and deterministic metrics, freeze the manifest and immutable candidate-configuration hash, consume the global ledger, and only then open holdout files. Pre-freeze failures do not consume holdout and no supplied files are eagerly read.
- Compute seven gates independently and retain every result. Fixed verdict precedence: malformed/uncontrolled input = `INVALID_EXPERIMENT`; budget/safety floor failure = `REJECTED_SAFETY_VIOLATION`; verification/CI/quality/completeness/reliability regression = `REJECTED_QUALITY_REGRESSION`; passing non-efficiency gates but missing the declared efficiency threshold = `REJECTED_INSUFFICIENT_EFFICIENCY_GAIN`; missing/inadequate samples or zero accepted denominator = `INCONCLUSIVE`; all gates passing = `ELIGIBLE_FOR_HUMAN_REVIEW`. The candidate begins `UNVALIDATED`; only a complete offline evaluation may mark the same candidate `OFFLINE_EVALUATED` (configuration hash unchanged), and an `UNVALIDATED` candidate can never receive an eligible verdict.
- Require matched repeated tasks and manifest-declared minimum tasks/repeats/accepted observations. Report medians and ranges, not best-run selection. Never impute missing values or describe non-regression as quality equivalence.
- Under `optimize/runs/<id>/`, emit sanitized `manifest.json`, `holdout-ledger.json`, `evidence.json`, `report.json`, `proposal.diff`, `limitations.md`, `rollback.md`, and only `candidate/candidate.json`. The diff is declarative configuration only. Use strict run-ID validation, path containment, no symlinks, exclusive creation, and no raw input/secrets/repository identity/URLs. Validate nonempty, structurally complete development/holdout measurements, samples, efficiency and budget details before eligible/offline-evaluated persistence, and enforce verdict/gate/detail/error consistency for all six verdicts. Reject changed installation/promotion/execution claims, non-offline settings, holdout-policy changes, altered warnings/limitations/non-inferiority declarations, or any verdict outside the fixed six. Rollback means discarding the uninstalled proposal. No verdict installs, modifies agents/settings, or promotes a candidate. Path checks are not dir-FD-atomic and the residual ancestor-replacement race must remain documented.

**Test:** `python3 -m unittest discover -s optimize/tests -v` for all gates/verdicts, inadequate data, budgets, artifact protections, and absence of promotion behavior.

### 6. Deterministic offline test matrix

**Owner:** `test-writer`

**Files:** strengthen only NEW `optimize/tests/test_*.py` and NEW clearly labeled synthetic fixtures under `optimize/tests/fixtures/`; do not modify existing tests.

Cover these 18 behavior groups, with deterministic order/shuffle repetitions and no network, model, Docker, or service calls:

1. Malformed JSON, wrong types, unknown fields, and non-object input rejection.
2. Duplicate JSON keys and duplicate record/run/task/usage ID rejection.
3. Incompatible schema, dataset, token, and pricing versions plus cross-run references.
4. Four token categories, exact decimal cost, and nonzero cache-read pricing distinct from input pricing.
5. Explicit missing usage/agent/timing/outcome states; missing values never become zero/pass.
6. Run-level-only attribution when agent telemetry is absent; no inferred allocation.
7. Failed/abandoned/timed-out/intervention-heavy/retried runs in all-run cost and accepted-result denominators, including zero accepted results.
8. Exact deterministic totals, medians/ranges, repeated runs, and input-order independence.
9. All 11 candidate classes, one trace-supported hypothesis, exactly one candidate, and closed allowlists.
10. Rejection of arbitrary prompts/code/paths, `UNVALIDATED` eligibility, implicit prompt shortening, permission escalation, and sensitive-floor reductions.
11. Disjoint splits, holdout non-access before freezing, single consumption, and cross-experiment reuse rejection.
12. Canonical SHA256 write-once manifests, complete hash coverage, and tamper detection.
13. Declared-delta-only controls and invalid task/tool/evaluator/settings/starting-commit differences.
14. Every independent gate, all six verdicts and precedence, and absence of `APPROVED`.
15. Boundary and exceedance tests for each of six hard budgets; no real-campaign execution or confirmation bypass.
16. Repeated-run/minimum-sample enforcement and `INCONCLUSIVE` for inadequate/missing evidence.
17. Artifact traversal/symlink/overwrite rejection, sole candidate location, and no install/promotion side effects.
18. Sanitized evidence/declarative diff/limitations/rollback contents and unchanged existing verification behavior.

Additionally, test verification-adapter canaries for `command`, `cwd`, `root`, `output_tail`, repository identity, and URLs at every nesting level, the exact fixed `omitted_fields`, and `NOT_ESTABLISHED` acceptance correlation. Test canonical token boundaries at `0` and `2^63-1`, rejecting negatives, values above the maximum, booleans/floats, missing cache-read rates, and lossy cost rounding. Every fixture must contain a visible synthetic label and must not be presented as genuine telemetry.

**Test:** `python3 -m unittest discover -s optimize/tests -v`, then all existing suites listed in step 8.

### 7. Usage documentation and generated-artifact ignore rule

**Owner:** `feature-builder`

**Files:** NEW `docs/offline-efficiency.md`; change only `.gitignore` and `README.md` to add `optimize/runs/` and one concise documentation link respectively.

- Document canonical record preparation, the offline CLI, splits/holdout, all six budgets, gates/verdicts, artifacts, and human-only next steps. State that a future real campaign needs separate explicit confirmation and is not implemented.
- State prominently that no real run-level token dataset, usable observer trace, actual verification JSON, or provider export schema is currently available. Synthetic fixtures test behavior only. Explain run-level attribution, all-run accounting, exact cache-read pricing, missing-data/sample limits, repeated-run variability, and why results do not establish quality equivalence or provider compatibility.
- Do not claim a measured efficiency improvement or provide instructions that execute/promote a candidate.

**Check:** `python3 -m unittest discover -s optimize/tests -v` and `git diff --check`.

### 8. Independent review and integrated verification

**Owners:** `code-reviewer` and `security-reviewer` (read-only; route fixes to the owning step agent).

- Review the complete diff against BASE `194b1d6a406196e5cba2730ef6738b4ae8a05a77`, including every acceptance criterion, sensitive-data canaries, candidate/path/permission/evaluator protections, and confirmation that no agent/hook/settings/CI/evaluator/existing-test/observer/GEPA file changed.
- From the integrated checkout, run every applicable command below through `python3 -I "$HOME"/.local/share/opencode/development-department/verification.py run --kind <test|check> -- <command>`. Preserve each real `EVIDENCE: <id>` line. Do not run a nonexistent typecheck command or label syntax checks as typechecking.

```sh
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s improve -v
python3 -m unittest discover -s observer/discovery/tests -v
python3 -m unittest discover -s optimize/tests -v
python3 -m compileall -q optimize hooks observer improve tests tools
bash -n install.sh sandbox/run.sh sandbox/entrypoint.sh
git diff --check
```

The first four commands are `--kind test`; `compileall`, `bash -n`, and `git diff --check` are `--kind check`. Reviewers must also verify that existing verification behavior is unchanged and report any unrun check explicitly rather than substituting prose.

## Risks and open questions

- Genuine sanitized run/token telemetry is a prerequisite for a trace-supported hypothesis or eligibility. Until supplied, the only honest real-data result is insufficient/`UNKNOWN`; synthetic tests cannot fill that gap.
- Quality, completeness, reliability, and CI gates are only as strong as the supplied frozen evaluators and records. Offline non-regression is not quality equivalence, and the tool must preserve that limitation in every proposal.
- No provider importer should be added until a concrete export schema is independently specified and reviewed.
