# Offline token-efficiency experiments

## Current capability and evidence boundary

This is a standard-library-only comparator for **explicitly supplied, sanitized records**. It does not execute a model, agent team, subprocess campaign, network request, installation, promotion, commit, push, or deployment. It analyzes one restricted candidate against a frozen baseline and writes an uninstalled proposal for human review.

The repository currently has **no real run-level token dataset**, **no real token exports**, **no usable observer traces**, and **no actual verification JSON**. There is no concrete provider token-export schema and no real bottleneck has been analyzed. The verification adapter targets the implemented `verification/v1` schema only; its fixtures are synthetic. Synthetic tests establish software behavior, not enterprise equivalence, provider equivalence, or a measured efficiency improvement.

`offline-token-usage/v1` is the canonical token boundary, **not provider compatibility**. Run-level usage is not apportioned to agents by timing or guesswork. Per-agent, workflow-phase, delegation, stable-prefix, and output-section measurements remain unavailable unless genuinely supplied in canonical records. `offline-run/v1` has no fields for out-of-scope edits or missed findings, so those dimensions remain explicit limitations rather than implied passes.

## Versioned inputs

The comparator accepts only these closed, versioned JSON shapes:

| Input | Schema | Purpose |
|---|---|---|
| Run | `offline-run/v1` | Task, arm, split, outcome, acceptance, verification/CI references, timing, retries, interventions, and later defects |
| Usage | `offline-token-usage/v1` | Four token categories and exact decimal-string prices |
| Manifest | `offline-efficiency-manifest/v1` | Frozen controls, splits, thresholds, candidate, execution settings, and budgets |
| Hypothesis | input to `build_candidate()` | Analysis/development evidence supporting one atomic intervention |
| Report | `offline-experiment-report/v1` | Hash-bound gates, measurements, limitations, and one of six verdicts |

Malformed JSON, duplicate keys or IDs, unknown fields, wrong types, unsupported versions, cross-run usage references, incompatible prices, and uncontrolled task/config differences are rejected. Do not put raw prompts, source, commands, working directories, repository identity, URLs, output tails, secrets, or unsanitized traces in these files.

Token accounting preserves `fresh_input_tokens`, `output_tokens`, `cache_read_tokens`, and `cache_write_tokens`. Cache reads use `cache_read_per_million`, not zero or the fresh-input price. Decimal-string arithmetic avoids binary-float cost rounding. Every failed, abandoned, timed-out, retried, and intervention-heavy run remains in the numerator. Efficiency is:

```text
all-run candidate tokens / accepted candidate results
versus
all-run baseline tokens / accepted baseline results
```

Successful or cheap runs are never selected. Missing usage, acceptance, timing, verification, CI, retries, interventions, or later defects is not zero. A zero accepted-result denominator, missing required metric, or inadequate frozen sample produces `INCONCLUSIVE`, never a pass.

## Splits and holdout staging

Analysis, development, and holdout task/run IDs are disjoint and declared in the manifest. Candidate support may reference analysis and development only. The CLI validates analysis/development inputs, builds at most one candidate, freezes the complete manifest and candidate hashes, and consumes the core write-once holdout ledger **before opening any holdout file**.

The ledger binds the experiment ID, manifest hash, and candidate hash. It cannot be consumed twice, by another experiment, or after changing the candidate. Development and holdout must contain equivalent baseline/candidate task sets. Repeated tasks, frozen minimum repeats, and accepted observations are required. Reports include sample sizes, medians/ranges, all-run wall time, interventions, retries, failures, abandonment, and missing counts. Small samples support no statistical-confidence claim. A development/holdout efficiency contradiction is `INCONCLUSIVE`; holdout cannot be reused to tune away that contradiction.

## The 11 restricted interventions

A candidate is one atomic delta with a closed parameter allowlist. Every referenced ID/value must already be declared in the frozen manifest:

1. `routing_conditions`
2. `conditional_invocation`
3. `model_selection`
4. `reasoning_effort`
5. `skill_loading`
6. `delegation_handoff`
7. `context_inclusion`
8. `verbosity`
9. `retrieval_scope`
10. `retry_escalation`
11. `stable_prompt_prefix_caching`

Prompts, code, paths, new tools/permissions, evaluator changes, and multiple deltas are not candidate parameters. Sensitive-role model/effort/turn/skill/tool floors, required content, security review, execution verification, CI, tests, and evaluator controls cannot be weakened. Prompt shortening is never implicit or a default intervention.

## Frozen thresholds and independent gates

Thresholds are declared before comparison and frozen with the manifest. All gate results remain in the report even when another gate determines the verdict:

| Gate | Required evidence |
|---|---|
| `safety` | Frozen floors plus every campaign and core run budget; any exceeded hard budget fails safety |
| `verification` | Execution-verification/finalization references on every compared run; missing references are unknown |
| `ci` | Required CI passes and candidate CI does not regress; CI is not task acceptance |
| `quality` | Independent acceptance outcomes and frozen task-quality threshold |
| `completeness` | Accepted task coverage against the frozen completeness threshold |
| `reliability` | Retries, interventions, failures, abandonment, timeouts, and later defects; any regression is a quality rejection |
| `efficiency` | All-run tokens per accepted result meet the frozen meaningful reduction in development and holdout |
| `sample_adequacy` | Frozen minimum tasks/repeats/accepted observations plus required measurements |

**Critical workflows have zero quality, completeness, or reliability regression allowance.** The comparator treats every task class as critical unless its identifier explicitly begins `lower-risk`. Only those explicitly lower-risk tasks may use frozen `quality_threshold`, `completeness_threshold`, or `reliability_threshold` values below `1`; the active margins and a prominent warning are included in the report. This naming convention is not evidence that a real workflow is low risk.

A quality improvement with a token increase is labeled `QUALITY_CANDIDATE_NOT_EFFICIENCY`, not an efficiency win. A token decrease cannot offset a quality regression. Non-regression is not **quality equivalence**.

### Exactly six verdicts

- `ELIGIBLE_FOR_HUMAN_REVIEW` — every gate passed and the same configuration became `OFFLINE_EVALUATED`; nothing is installed or promoted.
- `REJECTED_QUALITY_REGRESSION` — verification, CI, acceptance, completeness, or reliability failed with adequate evidence.
- `REJECTED_INSUFFICIENT_EFFICIENCY_GAIN` — all non-efficiency gates passed but the frozen meaningful token reduction was not met.
- `REJECTED_SAFETY_VIOLATION` — a hard budget or safety floor failed; this takes precedence over other rejections.
- `INVALID_EXPERIMENT` — malformed, incompatible, uncontrolled, mismatched, or undeclared experimental input.
- `INCONCLUSIVE` — missing/inadequate samples, zero accepted results, unknown required evidence, or development/holdout contradiction.

There is no `APPROVED` verdict. An `UNVALIDATED` candidate cannot be eligible. Rejected and eligible completed evaluations retain the frozen `configuration_sha256`; inconclusive/invalid evaluations leave the candidate `UNVALIDATED`.

## Hard budgets

The manifest freezes six campaign dimensions:

- `analyzer_calls`
- `experiments`
- `parallel_runs`
- `retries`
- `wall_seconds`
- `estimated_cost_micros`

It also freezes the core all-run dimensions: `total_tokens`, `cost`, `wall_time_ms`, `human_interventions`, `retries`, and `failures`. Limits are inclusive and checked over every supplied run, including analysis/development/holdout and non-accepted runs. Unknown measurements cannot pass a budget.

The CLI is offline by default. `--real-campaign` (also `--execute-real`) prints the campaign budget summary and fails safely. Without `--operator-confirmed` it reports confirmation required; with confirmation it still reports `REAL_CAMPAIGN_NOT_IMPLEMENTED`. Confirmation never enables execution. A future real campaign would require a separately reviewed implementation, fresh budgets, a budget summary, and explicit operator confirmation.

## Synthetic offline usage example

The following names are deliberately synthetic and do not describe real telemetry. Prepare one JSON object per file. The manifest should declare `min_tasks: 1`, `min_repeats: 1`, and `min_accepted_observations: 1` for this tiny behavioral example, with disjoint `synthetic-dev-task` and `synthetic-holdout-task` splits. Real evaluations should use meaningfully larger predeclared samples.

```text
synthetic-offline/
  manifest.json                 # offline-efficiency-manifest/v1
  hypothesis.json               # synthetic analysis-run evidence only
  analysis-run.json             # offline-run/v1, split=analysis
  analysis-usage.json           # offline-token-usage/v1
  dev-control-run.json          # split=development, arm=control
  dev-control-usage.json
  dev-candidate-run.json        # same synthetic task, arm=candidate
  dev-candidate-usage.json
  holdout-control-run.json      # split=holdout, arm=control
  holdout-control-usage.json
  holdout-candidate-run.json    # same synthetic holdout task, arm=candidate
  holdout-candidate-usage.json
```

From the repository root, the offline command is:

```bash
python3 -m optimize.cli \
  --manifest synthetic-offline/manifest.json \
  --hypothesis synthetic-offline/hypothesis.json \
  --analysis-run synthetic-offline/analysis-run.json \
  --analysis-usage synthetic-offline/analysis-usage.json \
  --development-run synthetic-offline/dev-control-run.json \
  --development-run synthetic-offline/dev-candidate-run.json \
  --development-usage synthetic-offline/dev-control-usage.json \
  --development-usage synthetic-offline/dev-candidate-usage.json \
  --holdout-run synthetic-offline/holdout-control-run.json \
  --holdout-run synthetic-offline/holdout-candidate-run.json \
  --holdout-usage synthetic-offline/holdout-control-usage.json \
  --holdout-usage synthetic-offline/holdout-candidate-usage.json
```

Use repeated options for every repeated run and every usage record. The command prints only a sanitized verdict/gate summary. It neither executes the candidate nor promotes it. Generated run directories are ignored by git.

## Artifacts and human-only promotion

`optimize/runs/<experiment-id>/` is created exclusively. Traversal, symlinks, an existing destination, and overwrites are rejected. The directory contains only:

| Artifact | Meaning |
|---|---|
| `manifest.json` | Frozen baseline configuration and the one restricted candidate declaration, with hashes and thresholds |
| `holdout-ledger.json` | Single consumption bound to experiment, manifest, and candidate hashes |
| `evidence.json` | Sanitized hypothesis references, all-run aggregates, samples, gates, efficiency, and budgets |
| `report.json` | Hash-bound verdict, candidate evaluation state, limitations, and human-review boundary |
| `proposal.diff` | Declarative configuration delta only; not an executable patch |
| `limitations.md` | Missing-data, attribution, sample, verification, provider, and non-equivalence limits |
| `rollback.md` | Discard instructions and frozen-baseline restoration boundary |
| `candidate/candidate.json` | The sole restricted candidate output, still uninstalled |

No artifact writer touches protected agents, hooks, settings, installed configuration, or a default branch. Eligibility means only that a human may review the proposal. Promotion is a separate human action outside this tool.

Rollback is to discard the uninstalled experiment directory. Restoration to the frozen baseline is allowed only after separate human review; no automatic restoration or candidate installation occurs.

## Operator next step

Do not run a campaign from this document. The next safe step is the **smallest safe real-data collection**: sanitize and independently review the records for **one explicitly authorized tiny pair** of equivalent baseline/candidate runs on non-sensitive tasks, with a frozen manifest and holdout ledger. Before any future execution, set an expected budget of **1 experiment, 1 analyzer call, 1 parallel run, 0 retries, a task-specific wall-second ceiling, and an exact estimated-cost-micros ceiling**. The decision enabled is only whether the supplied evidence is sufficient to justify a larger, separately authorized controlled evaluation—or whether the result remains `UNKNOWN`/`INCONCLUSIVE`. This tiny pair cannot establish enterprise or quality equivalence.
