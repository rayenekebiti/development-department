# development-department

A 9-agent development team for [Claude Code](https://claude.com/claude-code), plus a `team-lead` that
runs them in a loop until the work is built, tested, reviewed and verified. It runs on its own and
stops only when it needs something from you.

| # | Agent | Model | Owns | Preloaded skills | Edits code? |
|---|-------|-------|------|------------------|-------------|
| 1 | `feature-planner` | Opus (medium) | Request → approved plan | none | Plan files only |
| 2 | `frontend-ux` | Sonnet (high) | Presentation layer | frontend-design | UI code |
| 3 | `security-reviewer` | Opus (high) | Exploitable vulnerabilities | differential-review | No |
| 4 | `code-reviewer` | Opus (high) | Correctness of a diff | none | No |
| 5 | `auth-payments` | Opus (medium) | Identity, access, money | superpowers: TDD, stripe-best-practices | Auth/payment code |
| 6 | `feature-builder` | Sonnet | Application logic, one step | **ponytail**, superpowers: TDD | App code |
| 7 | `test-writer` | Sonnet | Coverage beyond the first test | superpowers: TDD | Test files only |
| 8 | `codebase-scout` | Haiku | Where things are | none | No |
| 9 | `boilerplate-renamer` | Haiku | Zero-logic changes | none | Mechanical only |
| – | `team-lead` | Sonnet (medium) | Runs the other nine | superpowers: dispatching-parallel-agents | Never |

Each agent preloads only the skills its role always needs (preloaded skills cost context from the first
turn). Any agent can load other installed skills on demand.

## Install

Needs Claude Code, Python 3 and git. Linux and macOS.

```bash
git clone https://github.com/rayenekebiti/development-department.git
cd development-department
./install.sh
```

The installer, at user scope (works in every project):

1. Copies the 10 agents to `~/.claude/agents/`, the Astryx routing helper to
   `~/.claude/tools/development-department/`, and the 7 hook scripts to `~/.claude/hooks/team/`.
2. Adds the hook entries to `~/.claude/settings.json` and sets `worktree.baseRef` to `head`, so an
   isolated agent starts from the latest integrated commit. Other settings and existing hook entries are kept.
3. Sets Ponytail's `defaultMode` to `off` (see [Plugins](#plugins)).
4. Adds 4 plugin marketplaces and installs 18 plugins, plus the `webapp-testing` skill.

Use `./install.sh --no-plugins` to skip step 4. Any file it replaces is first copied to
`~/.claude/backups/development-department-<time>/`. It is safe to run again.

### Optional: Astryx

[Astryx](https://github.com/meta/astryx) is Meta's Beta design system for **React and React DOM 19+**. It is a component,
theme, template and CLI toolchain, not a replacement for `frontend-ux`. Install its agent skill with:

```bash
./install.sh --astryx
```

This adds the `meta/astryx` marketplace and `astryx@astryx` plugin. It does **not** install Astryx into any
application. `frontend-ux` loads the skill on demand and uses the project's local CLI:

- Existing `@astryxdesign/core` project: follow its setup.
- Explicit user request when both React packages support 19+: install Core and CLI at the same exact version and initialize it.
- Anything else: preserve the current UI stack. An incompatible request is reported instead of triggering a
  React upgrade.

The routing helper is installed even with `--no-plugins`; without the plugin, the agent follows the project's
Astryx guide and CLI directly. Compatibility checks use the local Node/npm semver parser without downloads;
if it is unavailable, new adoption stays blocked. To add the plugin without running the installer:

```bash
claude plugin marketplace add meta/astryx
claude plugin install astryx@astryx
```

Use [the Astryx pilot](docs/astryx-pilot.md) to compare quality, accessibility, speed and cost before changing
this opt-in policy.

Then:

- Restart Claude Code.
- Sign in to the Context7 and Stripe MCP servers with `/mcp` in a `claude` session. Use a Stripe
  **test-mode** account. Until then the agents fall back to web docs and skip the Stripe tools.
- Optional: install the free scanners `security-reviewer` uses when they are present: OSV-Scanner,
  Gitleaks, Trivy, Bandit, gosec, eslint-plugin-security.

### Recommended: container boundary

Hooks are guardrails, not a security boundary. For work on untrusted or important repositories, run the
whole Claude Code process in the supplied Docker environment instead of relying on command regular
expressions. You need Docker with the Compose plugin.

```bash
./sandbox/run.sh --project /path/to/project
```

The container never sees your checkout. Each run gets a fresh clone of its current `HEAD` (uncommitted
and untracked files are not copied), so nothing the session writes - git hooks, config, filters - can run
on your machine through your checkout's `.git`. When Claude exits, the container saves any uncommitted
work as the branch `session-uncommitted`. Then every branch is fetched back into your checkout as
`sandbox/<branch>` with `fetch.fsckObjects` on; fetching runs none of the clone's hooks or config. The
clone is then deleted (the launcher says so if it cannot be), so no untrusted repository is left for a
git-aware shell prompt to enter (if the
fetch fails, the clone is kept only as a `.tar` archive under `~/.cache/development-department/clones/`).

Review `sandbox/*` with `git log -p` or `git diff` before checking a branch out or merging it. The
launcher warns when a branch changes files that can run on checkout, on `cd` or on commit: any dotfile
or dot folder (`.gitattributes`, `.gitmodules`, `.husky/`, direnv and editor config, hook-manager rc
files), `package.json`, `lefthook*`, `lint-staged.config.*`, any symlink or submodule, and your in-tree
hooks directory (as configured and as resolved) or any folder above it. Check those with `git diff`, because checking the branch out can be enough to run them. The
list is a review aid, not a guarantee: review every branch before checking it out. In the session, `host/*` are your branches as of its start and `origin` is your real upstream.

The launcher builds a local image, mounts only the session clone at `/work`, uses a dedicated container home
for Claude credentials, and passes no host API key or credential directory. The root filesystem is
read-only, capabilities are dropped, `no-new-privileges` is set, and the Docker socket is not mounted.
The agent sits on an internal-only network. Its only outbound route is a Squid proxy with the domain
allowlist in `sandbox/allowed-domains.txt`; remove GitHub/npm entries when they are not needed. Claude's
own strict Bash sandbox is also enabled, with unsandboxed retries and fail-open startup disabled.

On the first run, sign in inside the container. The dedicated Docker volume retains that login for this
project, not your host `~/.claude`. `CLAUDE_CODE_VERSION=<version> ./sandbox/run.sh ...` pins the CLI at
image build time; pin the Squid image by digest for a production deployment. Use a clean checkout with
test credentials only: the clone necessarily gives the agent every committed file in that project.
Review `sandbox/` before use and test your distribution's Docker/user-namespace policy. The launcher
serializes sessions for the same checkout, stops the proxy and removes containers/networks on exit. To
also remove the dedicated login volume and any archived session clones, run `./sandbox/run.sh --project /path/to/project --cleanup`.

### Optional: code graph (CodeGraph)

[CodeGraph](https://github.com/colbymchenry/codegraph) (MIT) indexes a project into a local graph of
symbols, calls and dependencies. With it, `codebase-scout`, `feature-planner`, `code-reviewer`,
`security-reviewer` and `boilerplate-renamer` ask "who calls X" or "how does X reach Y" in one query,
instead of grepping, and catch callbacks and interface implementations that grep misses. Without a
`.codegraph/` folder in the project, they search as before.

Install it with its anonymous usage statistics turned off before it ever runs:

```bash
curl -fsSL https://raw.githubusercontent.com/colbymchenry/codegraph/main/install.sh | DO_NOT_TRACK=1 sh
~/.local/bin/codegraph telemetry off
DO_NOT_TRACK=1 ~/.local/bin/codegraph install --target=claude --location=global --yes
```

The last command adds the CodeGraph MCP server to Claude Code, a short CodeGraph section to
`~/.claude/CLAUDE.md`, an allow rule for its tools, and a prompt hook that attaches graph context to
your own messages in indexed projects (subagents query the MCP tool themselves).
`codegraph uninstall` removes all of it. Then, in each project:

```bash
codegraph init --local-only    # builds .codegraph/ and keeps it out of git
```

Re-running `./install.sh` also switches CodeGraph telemetry off if CodeGraph is installed.

To use the team in one project only, copy `agents/` into `<project>/.claude/agents/`. A project copy
overrides the user-level one.

## Use it

**Let the lead run everything** (inside the container, or directly on the host):

```bash
claude --agent team-lead
```

Then describe the feature. To make it a project's default, put `{ "agent": "team-lead" }` in that
project's `.claude/settings.json`. The lead works on a feature branch. Every agent except the planner
has `isolation: worktree` and a `maxTurns` bound; editors commit to temporary branches, and the lead
inspects and cherry-picks their commits sequentially. Parallel file ownership must still be disjoint.
Reviewers receive explicit base/integrated SHAs, and the lead releases temporary worktrees and branches
after their reports or integrated commits are no longer needed. Plan approval covers these local commits,
never a push or deployment.

**Or call agents yourself** from any session, in plain words or by name:

```
Use feature-planner to plan X, then run the plan with the team.
@codebase-scout where is the session cookie set?
@feature-builder implement step 3 of docs/plans/2026-11-26-invoices.md
```

## The loop

```
plan ──> asks you: approve the plan? ──> build ─> check ─> tests ─> reviews ─> fixes ─┐
            (an inline question: it waits            ▲                                  │
             for your click, then goes on)           └──────── STATUS: IN PROGRESS ◄────┘
                                                               (hook sends it back, no reply needed)

pauses:  STATUS: NEEDS YOU  -> lists exactly what you must do. You reply, it continues.
         STATUS: BLOCKED    -> 3 failed fixes on one issue. You steer, it continues.
done:    STATUS: VERIFIED   -> Recorded checks + FINALIZED id; CI required when TEAM_REQUIRE_CI=1.
```

- **Decisions** (approve the plan, pick an option) come as an inline question. Answering doesn't end
  the run. At the plan checkpoint the lead shows the plan's goal, a Mermaid diagram of the flow the
  feature changes, and each step with its owner.
- **Things only you can do** (sign in with `/mcp`, add an env var, approve a commit or deploy) end the
  turn with `STATUS: NEEDS YOU`, one line per item. Do them, reply, and it picks up where it stopped.
- **How it keeps going:** `team_loop.py` is a Stop hook that reads the STATUS line at the end of each
  turn. On `IN PROGRESS` it sends the lead back to work. On anything else, or no STATUS line, it lets
  the turn end, so sessions that don't print STATUS lines are not affected.
- **Bounded autonomy:** it pauses after 12 automatic continues or 60 minutes (set `TEAM_LOOP_MAX` and
  `TEAM_LOOP_MAX_MINUTES` under `"env"` in settings), or when the same next step comes up 4 times in a
  row. Your next message resets the counters and clock. Each delegated agent also has its own turn cap.
- **Completion is checked:** `STATUS: VERIFIED` is rejected unless it names a valid `FINALIZED` record
  whose checks still match the current files. With `TEAM_REQUIRE_CI=1`, the record must also name GitHub
  checks that succeeded on the exact clean HEAD commit.
- **Local integration, explicit publication:** plan approval covers temporary worktree commits and
  feature-branch cherry-picks. The lead never pushes, deploys, or commits to the default branch without
  your explicit OK.

**Optional, `/goal`:** goal mode adds a second, independent check that won't let the run end until your
condition holds. It uses the same `STATUS: VERIFIED` line:

```
/goal Every step of <plan path> is implemented AND verification.py validates passing evidence on the final worktree AND code-reviewer's verdict on the final integrated diff is approve or approve with nits AND security-reviewer reports no critical or high findings AND no test was deleted, skipped or weakened AND verification.py finalize emits exactly one FINALIZED id before STATUS: VERIFIED. If the block says STATUS: BLOCKED or NEEDS YOU, or the loop reaches its turn/time budget, stop and report.
```

## Roles

Each role owns one thing. Anything outside it goes to the named teammate.

**1. `feature-planner`: request → approved plan**
- **Owns:** acceptance criteria; a Mermaid flow diagram of what changes; ordered steps (one commit each) with exact files, signatures, test command and owner.
- **Not its job:** writing code; visual design (`frontend-ux`); security sign-off (`security-reviewer`).
- **Call when:** a new feature, a change across 3+ files, or any design choice. Skip it for a clear 1–2 file fix.
- **Delivers:** `docs/plans/<date>-<feature>.md`, or questions if the request is ambiguous. The plan's
  **Flow** section is one diagram (`flowchart`, `sequenceDiagram`, `stateDiagram-v2` or `erDiagram`,
  at most ~15 nodes) using real function, route and table names, with new parts marked `NEW` and
  changed ones highlighted. In a project with `.codegraph/`, its edges come from the graph's call
  paths. GitHub and most editors render it; if `mmdc` (mermaid-cli) is installed, the planner checks
  that it renders.
- **Done when:** every path exists or is marked NEW, and every step has an owner and a test.

**2. `frontend-ux`: presentation layer**
- **Owns:** components, pages, layout, styling, design tokens, UI state, form messages, responsiveness, accessibility (WCAG 2.2 AA).
- **Not its job:** API or business logic (`feature-builder`); tokens, sessions, payment calls (`auth-payments`).
- **UI stack:** matches the existing project; uses Astryx only when already installed or explicitly requested on React 19+.
- **Call when:** a step changes what the user sees or touches.
- **Delivers:** UI code, plus screenshots at 375 / 768 / 1440 px.
- **Done when:** loading, empty and error states exist; everything works by keyboard; the console is clean.

**3. `security-reviewer`: exploitable vulnerabilities (read-only)**
- **Owns:** access control/IDOR, injection, XSS, auth and session flaws, payment tampering, SSRF, leaked secrets, headers, vulnerable dependencies.
- **Not its job:** style or general bugs (`code-reviewer`); applying fixes (it returns fix snippets to the code's owner).
- **Call when:** a change touches input, auth, payments, files, SQL, secrets or dependencies; before a release.
- **Delivers:** a verdict, then findings: severity, `file:line`, the attacker's request and result, the fix.
- **Done when:** every finding has a concrete exploit, and unchecked areas are listed.

**4. `code-reviewer`: correctness of a diff (read-only)**
- **Owns:** logic bugs, edge cases, plan and acceptance-criteria match, test quality, silent failures, needless complexity, convention breaks.
- **Not its job:** security analysis (it flags those to `security-reviewer`); editing.
- **Call when:** a step or feature passes its tests, before a commit or PR.
- **Delivers:** approve / approve with nits / changes required, plus each finding with its failing scenario.
- **Done when:** tests, types and lint have run, and every finding can be reproduced.

**5. `auth-payments`: identity, access, money**
- **Owns:** signup/login, sessions and cookies, OAuth/OIDC, MFA, password reset, role and permission checks, row-level security, API keys, Stripe checkout, subscriptions, webhooks, refunds.
- **Not its job:** how login or checkout pages look (`frontend-ux`); other business logic (`feature-builder`).
- **Call when:** a step touches who the user is, what they may access, or money.
- **Delivers:** code, plus abuse-case tests (another user's id, replayed webhook, tampered amount, expired token) and the env var names it needs.
- **Done when:** the abuse-case tests pass, in test mode only.

**6. `feature-builder`: application logic for one plan step**
- **Owns:** APIs, services, data models, migrations, jobs, CLI commands, integrations. The smallest complete change (ponytail), test first.
- **Not its job:** UI (`frontend-ux`); auth or payments (`auth-payments`); pure renames (`boilerplate-renamer`); design decisions (`feature-planner`).
- **Call when:** a plan step is assigned to it, or for a clear 1–2 file fix.
- **Delivers:** changed files, plus test commands and their results.
- **Done when:** its new test failed before the change and passes after, and the full suite, types and lint pass.

**7. `test-writer`: coverage beyond the builder's first test**
- **Owns:** edge cases, error paths, permission cases, regression tests for reported bugs, E2E tests for critical user journeys, property tests.
- **Not its job:** production code (it reports bugs with a failing test instead); the builder's own TDD test.
- **Call when:** a feature is built, a bug is reported, or a module is under-tested.
- **Delivers:** test files, run results, and bugs found.
- **Done when:** each test fails if its behaviour breaks; nothing is skipped or flaky.

**8. `codebase-scout`: where things are (read-only)**
- **Owns:** definitions, usages, call sites, the files of a feature, the existing pattern to copy, config, route and env keys.
- **Not its job:** opinions, design, review, edits.
- **Call when:** any "where / which file / how is X wired" question, and before planning.
- **Delivers:** a 1–3 sentence answer, a `file:line` list grouped by role, and what it didn't find.
- **Done when:** it has opened and confirmed every location it lists.

**9. `boilerplate-renamer`: zero-logic changes**
- **Owns:** renames of symbols, files, routes and keys in every case form; moves with import fixes; scaffolds copied from an existing example.
- **Not its job:** anything that needs a decision. New logic goes to `feature-builder`. Renaming a public API, DB column or URL needs your OK.
- **Call when:** the change is mechanical and its result is fully specified.
- **Delivers:** files changed, any remaining old-name references, check results.
- **Done when:** grep finds no stray old name, and build, types and tests pass.

### Without team-lead: routing in CLAUDE.md

Subagents don't talk to each other; the main session passes one agent's report to the next. To have a
normal session route work on its own, add this to a project's `CLAUDE.md` (or `~/.claude/CLAUDE.md`):

```markdown
## Agent team
- New feature or non-trivial change: `feature-planner` first, then follow its plan's owners.
- Code search ("where is X"): `codebase-scout`. Renames/moves/scaffolding: `boilerplate-renamer`.
- Plan steps: `feature-builder`; UI: `frontend-ux`; login/roles/payments: `auth-payments`.
- After building: `test-writer` for gaps, then `code-reviewer` and `security-reviewer` in parallel.
- Run independent agents in parallel. Pass each agent the plan path and the previous agent's report.
```

## Plugins

| Used by | Plugin | Marketplace |
|---------|--------|-------------|
| all | `superpowers` | `anthropics/claude-plugins-official` |
| frontend-ux | `frontend-design` | official |
| frontend-ux (optional) | `astryx` (on-demand skill and CLI guidance) | `meta/astryx` |
| frontend-ux, test-writer | `playwright` (browser MCP), `webapp-testing` skill | official, `anthropics/skills` |
| feature-builder, code-reviewer | `ponytail` | `DietrichGebert/ponytail` |
| security-reviewer | `claude-security`, `security-guidance` | official |
| security-reviewer | `static-analysis`, `audit-context-building`, `differential-review`, `insecure-defaults`, `supply-chain-risk-auditor`, `variant-analysis` | `trailofbits/skills` |
| test-writer | `property-based-testing` | `trailofbits/skills` |
| code-reviewer | `pr-review-toolkit` | official |
| auth-payments | `stripe` | official |
| planner, builders | `context7` (docs MCP) | official |
| everyone | `guard-pack`, `protect-tests` (safety hooks) | `karanb192/claude-code-hooks` |
| scout, planner, reviewers, renamer | CodeGraph (code graph MCP, optional) | `colbymchenry/codegraph` |

**Ponytail is set to off by default.** Otherwise the plugin turns its mode on in every session and
every agent. `feature-builder` still gets it because it preloads the skill. Type `/ponytail` in a
session to turn it on there.

`security-reviewer` is told not to use Semgrep; it uses the free scanners above when installed and lists
missing ones under "not checked".

## Hooks

**From plugins:** `guard-pack` blocks dangerous commands (`rm -rf ~`, `curl | sh`), reads of `.env` and
keys, agent edits to Claude settings, hooks or agent files, and any commit, push or `gh pr merge` on
`main`. So agents work on a branch and open a pull request, and **you** merge it. `protect-tests`
blocks deleting tests or adding skip markers instead of fixing code. `security-guidance` warns about
risky patterns on edits.

**Custom** (`hooks/`, Python 3 stdlib, no network, no AI calls):

| Hook | Event | Applies to | What it does |
|------|-------|-----------|--------------|
| `readonly_guard.py` | PreToolUse Bash, in the agent file | security-reviewer, code-reviewer, codebase-scout | Denies shell commands that write: file redirects, `sed -i`, `rm`/`mv`/`cp`, git writes, package installs, `--fix`/`--write`. Tests, linters and builds still run |
| `test_integrity_guard.py` / `agy_test_integrity_guard.py` | PreToolUse | every session | Blocks test skipping/weakening, test-filter/masking flags, and hook, agent, settings, evidence, loop-state, or override-state tampering in real time |
| `test_integrity.py` | imported by guards, gates, `verification.py`, and `tools/test_integrity.py` | every session | AST/diff test-weakening analyzer, test-command/count validator, and operator override store |
| `evidence_gate.py` | SubagentStop | feature-builder, test-writer, auth-payments, boilerplate-renamer, frontend-ux | Requires actual `EVIDENCE` records with exit 0 on the current worktree and clean `test_integrity.check_diff`; prose is not accepted, including on retries. A structured `VERIFICATION BLOCKED: <reason>` may return, but cannot be finalized |
| `verification.py` | CLI + imported by gates | coding agents and team-lead | Executes commands, validates test commands and runner counts (`--kind test`), hashes tracked and non-ignored untracked files, requires an unfiltered full-suite test run plus `test_integrity.check_diff` on `finalize`, and optionally verifies GitHub CI on exact HEAD |
| `live_key_guard.py` | PreToolUse | every session | Blocks any tool call containing a Stripe live secret (`sk_live_`, `rk_live_`). Test keys and `pk_live_` pass |
| `format_if_configured.py` | PostToolUse Edit/Write | every session | Formats the edited file only with what the project already has: its own `node_modules/.bin/prettier`, ruff if configured, `gofmt`, `rustfmt`. Never downloads anything |
| `team_loop.py` | Stop + UserPromptSubmit | sessions that print STATUS lines | Bounded auto-continue plus validation of the finalization record |
| `agent_panes.py` | SubagentStart + SubagentStop | sessions inside tmux | Shows each running subagent in its own view-only pane (see [Agent panes](#agent-panes)) |

`settings/settings-snippet.json` has the settings entries, if you'd rather add them by hand. Keep its
`worktree.baseRef=head` setting when using isolated agents.

### Agent panes

When Claude Code runs inside tmux 3.x (Python 3.9+, tested on Linux), each subagent gets a pane beside
your own that shows its text and tool calls. It closes 10 seconds after the agent finishes. Outside tmux
nothing happens. Restart running sessions after installing, because hooks load at session start.

- Focus stays on your pane. Agent panes share a column that starts at 40% of your pane's width.
- Agent panes accept no input. To close one early, select it and press `prefix` + `x`.
- If another `SubagentStop` hook blocks the stop, the pane stays (or reopens) until the real finish.
- An API error (such as a rate limit) or a user interrupt closes the pane after the same delay, unless the
  agent writes again within the delay.
- If a stop is never reported otherwise, the pane closes after 30 minutes without transcript activity.
- On a small terminal, tmux has no room to split further and extra agents get no pane.
- Obvious secrets (common key and token formats, bearer, password, secret and API key values) are shown as
  `[redacted]`. This is a best effort, not a guarantee.
- Pane titles turn on `pane-border-status` for the window and leave it on. Undo it with
  `tmux set-option -w -u pane-border-status`.
- `AGENT_PANES_DELAY` (default 10) and `AGENT_PANES_IDLE` (default 1800), in seconds, are read from the
  environment `claude` starts in. A value that is not a finite number of 0 or more means the default.

### Verification and CI acceptance

Run checks through the runner, using separate argv arguments rather than a shell string:

```bash
python3 -I "$HOME"/.claude/hooks/team/verification.py run --kind test -- python3 -m unittest discover -s tests
# output ends with: EVIDENCE: <id> (exit 0; tree ...)
```

The runner prints the real command output and stores a bounded tail, exit code, repository, HEAD, and a
SHA-256 fingerprint of every tracked and non-ignored untracked file under `~/.claude/hooks-state/verification`
(mode 0700/0600). Any subsequent source or file-mode change makes the id stale. A command that changes HEAD
or the worktree while it runs is rejected because its output cannot describe one immutable tree. Dirty
submodules must be cleaned before verification. Editing agents report both `EVIDENCE` and `WORKTREE`; the
gate fingerprints that reported isolated checkout rather than assuming the parent session's cwd is correct.
The evidence directory must be outside an untrusted agent's write control; otherwise these records are
integrity aids, not tamper-proof evidence.

After final reviews, `team-lead` or `code-reviewer` can inspect the branch diff for weakened tests with `tools/test_integrity.py check`, then bind all current checks together:

```bash
python3 -I "$HOME"/.claude/tools/development-department/test_integrity.py check --base <base-sha>
python3 -I "$HOME"/.claude/hooks/team/verification.py finalize --evidence <test-id> --evidence <lint-id>
# FINALIZED: <id>
```

### Test integrity and operator overrides

- **Real-time guard (`PreToolUse`):** `test_integrity_guard.py` (and `agy_test_integrity_guard.py` in Antigravity) blocks edits that introduce test skips/xfails/`.only` markers, vacuous assertions, weakened checks, or config exclusions, rejects test-filter/masking flags in shell commands, and denies writes to installed hook, agent, settings, evidence, loop-state, or override-state paths.
- **Runner and finalization checks:** `verification.py run --kind test` rejects trivial or filtered test commands (e.g., `-k`, `--ignore`, `--skip`, `|| true`) and records parsed runner counts (failing validation on `0` tests ran or skipped/xfailed tests). `verification.py finalize` requires an unfiltered full-suite test `EVIDENCE` record and passes `test_integrity.check_diff` against the base SHA.
- **Intentional spec/test changes:** When an intentional spec change requires modifying or removing existing tests, agents pause with `STATUS: NEEDS YOU` and ask the human operator to grant a scoped override from an interactive terminal outside agent tools:

```bash
python3 -I tools/test_integrity.py grant-override --project . --files tests/example.py --reason "spec change: ..."
```

`grant-override` refuses non-TTY or agent-session environments and scopes the exemption to the bound project, base SHA, and listed files (use `tools/test_integrity.py status` or `revoke-override` to inspect or clear overrides).

For enterprise acceptance, set `TEAM_REQUIRE_CI=1`, commit and push the feature branch after approval, then
add `--require-ci`. This requires a clean worktree, checks executed on the same HEAD, and successful GitHub
check runs/commit statuses for that exact SHA. Configure those workflows as **required status checks** in
GitHub branch protection so neither the lead nor another contributor can merge a self-report instead. The
repository's own `.github/workflows/verify.yml` runs its hook, verification, and prompt-improvement tests.
Local finalization without CI is explicitly reported as `Acceptance: local only`.

## Uninstall

1. Delete the 10 agent files from `~/.claude/agents/`, the folder `~/.claude/hooks/team/`, and
   `~/.claude/tools/development-department/`.
2. Remove the hook entries that point to `.claude/hooks/team/` from `~/.claude/settings.json`.
3. Optionally remove plugins with `claude plugin uninstall <name@marketplace>` (including `astryx@astryx`).

## Evaluation and cost

More agents are not assumed to be better. The lead already routes clear 1–2 file changes past the planner,
and turn/time limits bound autonomous work. There are no published comparative results proving that the
full team beats a simpler workflow. Follow [docs/evaluation.md](docs/evaluation.md) to compare baseline and
team runs on the same tasks, measuring accepted CI results, wall time, interventions, tokens and later
defects. Adopt the full workflow only where those measurements justify it.

For the sanitized offline comparator and its human-review boundary, see [docs/offline-efficiency.md](docs/offline-efficiency.md).

## Caveats

- Preloaded `skills:` may not load when agents run as experimental agent-team teammates. They still
  load skills on demand through the Skill tool.
- `playwright` and `context7` run external MCP servers and may receive code or repository context. Read
  third-party skill packs before installing them; use the container allowlist and test-only credentials.
- Astryx is Beta and React 19+ only. Its plugin is opt-in and never changes a non-Astryx app's dependencies by default.
- The read-only guard stops accidental writes, not a determined bypass. "Test files only" and "plan files
  only" remain role instructions, not per-role filesystem ACLs. Worktrees isolate parallel checkouts;
  the container isolates the whole Claude process from the host.
- `live_key_guard.py` recognizes specific Stripe live-key patterns, not secrets generally. The sandbox's
  dedicated credentials and egress restrictions are the stronger boundary.
- Evidence is generated by real subprocess execution, not inferred from a report. It is not a substitute
  for required CI, and a writable evidence store can be tampered with by a malicious agent.

## License

MIT. See [LICENSE](LICENSE).

## Self-improvement (GEPA)

`improve/gepa_agent.py` tunes one agent's prompt with [GEPA](https://github.com/gepa-ai/gepa), scored on sample questions with known `file:line` answers (`improve/tasks/<agent>.json`, run against `improve/fixtures/`). The design follows hermes-agent-self-evolution: questions with known answers → GEPA → checks on each rewrite (size limit, kept headings, every sentence containing "never" kept word for word) → a pull request you review. A question's score is the F1 of the `file:line` citations in the answer, so both missed answers and wrong citations lower it. Model calls go through the `claude` CLI. The agent being tested only gets Read, Grep and Glob. Nothing is installed: each run writes `report.json`, `proposal.diff` and, if the prompt scored better, the new agent file to `improve/runs/<agent>-<time>/`.

```bash
python3 -m venv .venv && .venv/bin/pip install gepa
.venv/bin/python improve/gepa_agent.py codebase-scout --budget 18
# tests for the scorer and the checks (no model calls)
python3 -m unittest discover -s improve
# Astryx routing and installer tests (no model calls or network; the claude CLI is faked)
python3 -m unittest discover -s tests -v
# self-test: start from a deliberately weak prompt
.venv/bin/python improve/gepa_agent.py codebase-scout --budget 30 --seed-file improve/tasks/selftest-weak-scout.md
```
