# Evaluate the team instead of assuming it helps

This repository does **not** claim that nine agents are faster, cheaper, or more correct than one agent.
No comparative benchmark results ship with the project. Use this protocol on representative tasks from
your own repositories before adopting the full workflow.

## Controlled comparison

For each task, compare two isolated runs starting from the same commit:

- **Baseline:** one Claude Code session with the smallest suitable model and no team-lead.
- **Team:** `team-lead` with the same task, acceptance criteria, tools, sandbox, and time ceiling.

Use a fresh isolated checkout and a fresh session for every run: a new worktree on the host, or a fresh
standalone full clone for the container launcher (linked worktrees point outside the container mount).
Do not give either arm the other's answer. Disable prompt self-improvement while evaluating. Keep the task
set fixed, include small fixes as well
as features, and publish failed or abandoned runs rather than selecting successes.

Record for each run:

| Metric | Source |
|---|---|
| Wall time to accepted result | External timer, from prompt to accepted CI |
| Input/output/cache tokens and estimated cost | Claude `/usage` export or OpenTelemetry, including subagents |
| Human interventions | Operator log |
| Acceptance | Required CI on the exact final commit, never the agent's summary |
| Defects found later | Review or follow-up issue during a fixed observation window |
| Residual diff | Tests added/deleted and unrelated files changed |

Run each task more than once when the budget permits; model outputs vary. Report median and range, not
just the best team run. A task that needs only one or two files should normally use the team's documented
small-change path or the baseline, not all nine roles.

## Decision rule

Adopt the full team only for task classes where its improvement in accepted results or escaped defects
justifies its measured latency and token cost. Otherwise use the simpler workflow. Preserve the raw
session logs, commit SHAs, CI links, and a filled copy of this table with the evaluation so another
person can reproduce the conclusion.

| Task | Arm | Commit | CI | Minutes | Tokens/cost | Interventions | Later defects |
|---|---|---|---|---|---:|---:|---:|
| | | | | | | | |
