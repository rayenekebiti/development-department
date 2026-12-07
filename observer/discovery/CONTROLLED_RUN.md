# Controlled observer run

One real `team-lead` workflow on the tiny coupon fixture, observed through Claude Code hooks, with
correlation based only on identifiers present in the real payloads.

**Verdict: SUCCESS for the observation foundation**, with the limitations listed at the end. This is
not evidence of token efficiency, self-optimization, or production readiness.

> **Launcher hardened after this run.** The run below used the operator's real `HOME` and an allowlist
> with `Bash(python3:*)` and `Bash(find:*)`. A security review flagged both; the launcher now runs with
> a throwaway `HOME`, token authentication, exact command rules and the Claude Code Bash sandbox as the
> filesystem boundary. See
> [Hardening after the security review](#hardening-after-the-security-review). The run has not been
> repeated with the hardened launcher yet.

| | |
|---|---|
| Final run | `run-20261206T121632Z-315acd88` |
| Session ID | `b9c64ba2-1aba-4be5-a67a-7b12b0673e1d` |
| Source revision | `235e6160ab40caccfda140df543a0eef84663d91`, clean tree (0 dirty paths). Rebased afterwards onto `origin/main` (`ba50b40`); `observer/`, `agents/` and `settings/` are byte-identical between the run revision and the PR head |
| Workflow / fixture | `team-lead-full` / `coupon-order-v1` (template tree sha256 `8c76e13c7908fc7869bc83f48279bbf95717b602b672e767c5a5d1e942d9305d`) |
| Effective observer settings | sha256 `7a8f7adfe97419f010f51e4ad17b75e2b77823539f23806fd3960d3d0f3826a8` |
| probe.py / launcher.py / agents | `5eeb658c…fbbc1a` / `6952675e…27c54d4` / `027cf7d3…9025ede` (sha256) |
| Start / end (UTC) | 2026-12-06T12:16:32 / 2026-12-06T12:21:37 |
| Trace | `observer/discovery/runs/run-20261206T121632Z-315acd88/events.jsonl` (local, git-ignored), sha256 `725e4150514ac3db5f949c1a50cd6765bb7ad2c689593c5cbaa7f2ae39a03ec4` |
| Runtime | Claude Code 2.1.332, model `claude-opus-5-5` (team lead), Python 3.14.4, git 2.53.0, Linux 7.0.0-44-generic |

---

## BEFORE

### Previous failure

The earlier launcher drove the interactive terminal UI through a pseudo-terminal, with a temporary
`HOME`/`CLAUDE_CONFIG_DIR` holding a copied login, and project-only settings in a disposable fixture.
No attempt produced a hook event.

| Attempt (UTC) | Exit | Stage reached | Terminal state | Hook events |
|---|---:|---|---|---:|
| 2026-12-02T03:39 | 1 | process exited after 10.6 s | not recorded | 0 |
| 2026-12-02T03:52 (`step2-startup-01`) | 143 | killed at 600 s idle timeout | not recorded | 0 |
| 2026-12-02T04:09 (`step2-startup-02`) | 143 | killed at startup idle timeout | `onboarding_theme` | 0 |
| 2026-12-02T04:11 (`step2-startup-03`) | 143 | onboarding confirmed, then idle | `unclassified_output` | 0 |
| 2026-12-06T11:20 reproduction (`before-repro-20261206T112052Z`) | 143 | onboarding confirmed, then idle | `login_required` | 0 |

The reproduction ran the unchanged `origin/main` launcher with a fresh, credential-free temporary `HOME`
(the old copied login was deliberately not reused, see below).

### Classification and root cause: CONFIGURATION

A fresh config directory has never completed first-run setup (its `.claude.json` has no onboarding or
theme state), so the interactive UI shows the theme picker and then the login screen before any session
exists. `SessionStart` and every other hook fire only after that, so the probe could never run. The
first attempt's exit 1 left no diagnostic and stays **UNKNOWN**.

A secondary **AUTHENTICATION** hazard: the temporary `HOME` held a copied OAuth credential whose access
token had expired and whose refresh token no longer matched the live login (it had since rotated).
Refreshing with it could trip refresh-token reuse detection on the user's real session, so it was not
used and is not part of the fix.

### Minimal fix

Run the workflow in print mode (`claude -p --output-format stream-json`), which has no onboarding or
trust screens, with the existing login used in place (never copied). Hook state is isolated through
the variables the hooks already honor (`TEAM_LOOP_STATE_DIR`, `CLAUDE_TEAM_EVIDENCE_DIR`), kept beside
the fixture outside the repository in a `0700` directory. Controls used for this run (since tightened,
see [Hardening](#hardening-after-the-security-review)):

- project setting sources only, plus one generated `--settings` file: the probe on every hook event and
  the repository's `settings/settings-snippet.json` hooks and `worktree.baseRef: head`, unchanged;
- `--strict-mcp-config` with no MCP servers; `--permission-mode acceptEdits`;
  `--permission-prompts none` (anything that would prompt is denied, never approved);
- an explicit `--allowedTools` list: file tools, `Agent`, `AskUserQuestion`, `python3`, read-only shell
  utilities and the local git subcommands the workflow needs (status, diff, show, log, ls-files,
  rev-parse, merge-base, branch, checkout, switch, add, commit, cherry-pick, worktree). No `git push`,
  `fetch`, `remote` or `config`; nothing broadens network access;
- `--max-budget-usd 20` and a 75-minute timeout per invocation, 150 minutes and 3 invocations overall;
- inherited `CLAUDE*` variables from the host Claude Code session are dropped (34 in these runs) so the
  CLI starts like a fresh terminal session; no credential variable was present.

Each run copies `fixture/` (now in the repository) into a fresh committed repository under
`~/development-department-observer-fixtures/<run-id>` with this checkout's `agents/*.md` as project
agents. The fixture's git repository has a baseline commit because worktree-isolated agents need one.
The request now permits local commits on the feature branch and temporary agent branches, because
`feature-builder` and `test-writer` run in worktrees and must commit for integration. It still forbids
pushing, dependencies, external services and `.claude` changes.

### Scope of the scripted plan approval

The launcher sends exactly one fixed reply when the team lead's last line asks for the user:
"I approve the plan as written. Continue the approved workflow: build, independent tests, both reviews
and final verification. Do not push." It covered local commits inside the disposable fixture only:

- the fixture repository has **no remote** (`git remote` is empty), and `git push` is not allowed;
- fixture `main` stayed at the baseline commit; all work landed on the local `feature/coupons` branch;
- edits are limited by `acceptEdits` to the fixture directory; any other write, deploy or network
  action would have needed a permission prompt, which `--permission-prompts none` denies.

---

## AFTER

### Final run: `run-20261206T121632Z-315acd88`

| Invocation | Input | Exit | Duration | Turns | Cost (USD) | Last-line marker | Permission denials |
|---|---|---:|---:|---:|---:|---|---|
| 1 | request | 0 | 86 s | 6 | 0.39 | NEEDS YOU (plan checkpoint) | 1 (Bash) |
| 2 | fixed plan approval | 0 | 219 s | 17 | 1.63 | VERIFIED | 6 (Bash) |

Launcher outcome `workflow_returned`, launcher exit 0, no stderr lines, no timeout. The stopping point
was checked against the fixture, not taken from the model's text:

- fixture `feature/coupons` = `c1009b4`: plan, implementation, README and edge-case test commits on top
  of baseline `81e388a`; 5 files changed; 15 fixture tests pass; agent worktrees were removed;
- the evidence store holds a `final` record on HEAD `c1009b4` (clean, CI not required), citing a passing
  `test` check recorded on that same HEAD.

Delegations observed (agent types from `SubagentStart`): feature-planner, feature-builder (twice),
test-writer, code-reviewer, security-reviewer.

### Hook events and correlation

From `correlations.json` (all counts from the real trace):

| Measure | Count |
|---|---:|
| Events received / accepted / rejected | 131 / 131 / 0 |
| Malformed trace lines | 0 |
| By hook | PreToolUse 53, PostToolUse 43, PostToolUseFailure 3, PermissionRequest 7, SubagentStart 6, SubagentStop 8, SessionStart 2, SessionEnd 2, Stop 2, UserPromptSubmit 2, InstructionsLoaded 3 |
| Tool pre/post pairs by `session_id + agent_id + tool_use_id` | 46 (3 ending in `PostToolUseFailure`) |
| PreToolUse with no terminal event (UNAVAILABLE) | 7 |
| PostToolUse with no PreToolUse | 0 |
| Tool events missing `tool_use_id` / ambiguous | 0 / 0 |
| Subagent lifecycles by `session_id + agent_id` | 6 (2 extra repeated stops) |
| Unmatched or ambiguous subagent events | 0 |
| Delegation calls (Agent tool) linked / unlinked | 6 / 0 |
| PermissionRequest events that cannot be linked | 7 |

Every delegation link uses the `agentId` returned in the Agent tool's `tool_response`, matched to the
`agent_id` of `SubagentStart`/`SubagentStop` in the same session. The 7 unmatched `PreToolUse` events
are Bash calls by team-lead (2), feature-builder, code-reviewer and security-reviewer (3), each
observed beside one of the 7 `PermissionRequest` events, which matches the 7 permission denials the
CLI reported. `PermissionRequest` has no `tool_use_id`, so which request belongs to which call stays
**UNKNOWN**; adjacency is not used as evidence.

### Real payload structure (Claude Code 2.1.332)

Field names and types only; values were never stored beyond the probe's allowlist.

- **Common:** `session_id`, `transcript_path`, `cwd`, `hook_event_name`; `prompt_id` on all events
  except `SessionStart`; `agent_type` is present on main-session events of a `--agent` session
  (`team-lead`), with no `agent_id`.
- **Subagent context:** `agent_id` and `agent_type` on the subagent's own tool events and on
  `SubagentStart`/`SubagentStop`. Main-session tool events have no `agent_id`.
- **PreToolUse:** `tool_name`, `tool_input`, `tool_use_id`, `permission_mode`, `effort`.
- **PostToolUse:** as PreToolUse plus `tool_response`, `duration_ms`.
- **PostToolUseFailure:** as PreToolUse plus `error`, `is_interrupt`, `duration_ms`; no `tool_response`.
- **PermissionRequest:** `tool_name`, `tool_input`, `permission_suggestions`; **no `tool_use_id`**.
- **Agent `tool_response`:** always `agentId`; synchronous results add `agentType`, `content`, `usage`,
  `totalTokens`, `totalToolUseCount`, `toolStats`, and `worktreePath`/`worktreeBranch` for isolated
  agents; asynchronous launches return `isAsync`, `status`, `outputFile`, `canReadOutputFile`.
- **SubagentStop:** `stop_hook_active`, `agent_transcript_path`, `last_assistant_message`,
  `background_tasks`, `session_crons`. One agent emits a **new `SubagentStop` for each stop attempt**
  when a SubagentStop hook blocks (feature-builder and test-writer here, both behind the evidence gate).
- **SessionStart:** `source`, `agent_type`; on resume also `seconds_since_last_response`,
  `context_tokens`, `prompt_cache_likely_expired`, `estimated_cache_write_usd`.
- **Stop:** `stop_hook_active`, `last_assistant_message`, `background_tasks`, `session_crons`.
- **SessionEnd:** `reason`. **InstructionsLoaded:** `file_path`, `memory_type`, `load_reason`.
- **StopFailure** (seen only in the rate-limited attempt): `error`, `last_assistant_message`, plus
  `agent_id`/`agent_type` when a subagent fails.

`parent_tool_use_id` never appeared in any payload, so delegation is linked only through the returned
`agentId`.

### Changes made because of this evidence

- `correlate.py`: `PreToolUse` pairs with `PostToolUse` **or `PostToolUseFailure`** on the same explicit
  key; one `SubagentStart` owns every `SubagentStop` of the same `session_id + agent_id`; pairing is
  symmetric, so duplicates are `AMBIGUOUS` instead of being double-counted; events missing a key, unmatched
  events, malformed trace lines and `PermissionRequest` events are counted in a new `summary`.
- `probe.py`: unchanged. Its allowlist already captured every identifier the runtime emits.
- `tests/test_real_schema.py`: 15 tests using **synthetic fixtures derived from the real schema** (key
  sets as observed, invented values). They cover explicit-ID tool pairing (main and subagent),
  failure pairing, denied calls, missing `tool_use_id`, out-of-order and duplicate events, cross-session
  and cross-agent isolation, async delegation by returned `agentId`, unknown delegation, repeated
  subagent stops, duplicate starts, rejected probe records, malformed trace lines, and allowlist
  sanitization of unexpected sensitive fields. The existing synthetic tests are unchanged.

### All attempts after the fix

| Run | Source | Kind | Outcome | Events |
|---|---|---|---|---:|
| `preflight-smoke-112530` | uncommitted | haiku, one Agent call; **not the controlled run** | SessionStart, 2 tool pairs, 1 lifecycle, 1 delegation linked | 12 |
| `preflight-failure-112603` | uncommitted | haiku; compound command | needed approval, auto-denied: unmatched PreToolUse + PermissionRequest | 6 |
| `preflight-permissions-112628` | uncommitted | haiku; failing, `cd &&` and `$HOME` commands | showed `PostToolUseFailure` carries `tool_use_id`; the other two were allowed | 10 |
| `run-20261206T112702Z-7f962fec` | `b522abe` | full workflow | marker VERIFIED; fixture finalization on `3863ecc`; 157 events, 52 tool pairs, 8 unmatched pre, 5/5 delegations linked; exposed repeated `SubagentStop` | 157 |
| `run-20261206T113744Z-bf4fc2eb` | `ddd746f` | full workflow | **failed, RESOURCE_LIMIT**: exit 1 after 16 s; the planner subagent hit an API `rate_limit` error (`StopFailure`), the Agent call ended in `PostToolUseFailure`, no marker; 1 delegation left unlinked and its SubagentStart unmatched | 14 |
| `run-20261206T121632Z-315acd88` | `235e616` | full workflow, **final** | success (above) | 131 |

The rate-limit classification for the failed run comes from the error type recorded in the local session
transcript (read in memory; only the type was printed). It is an account usage limit, not an observer
or workflow defect. The run used the same bounds and controls as the others.

### Verification commands (after rebasing onto `origin/main`)

| Command | Result |
|---|---|
| `python3 -m unittest discover -s observer/discovery/tests -v` | 38 tests, OK |
| `python3 -m unittest discover -s tests -v` | 84 tests, OK |
| `python3 -m unittest discover -s improve -v` | 20 tests, OK |
| `python3 -m unittest discover -s optimize/tests -t . -v` | 174 tests, OK |
| `bash -n install.sh sandbox/run.sh sandbox/entrypoint.sh sandbox/snapshot.sh` | OK |
| `python3 -m compileall -q hooks improve tests optimize observer tools` | OK |
| `git diff --check origin/main` | no whitespace errors |
| `python3 -I observer/discovery/launcher.py` (final run) | exit 0, outcome `workflow_returned` |

The observer tests already run in CI (`.github/workflows/verify.yml`, step "Test observer discovery").

### Data handling

- The trace and correlations hold only allowlisted identifiers, event and tool names, agent types, and
  key-name/type schemas. An audit of both runs found no prompt, command, file content, fixture term or
  home path in `events.jsonl` or `correlations.json`.
- No raw hook payload was ever written: the probe sanitizes in memory. The launcher reads stream-json and
  stderr in memory and persists only counts, fixed categories and allowlisted init/result fields.
- `runs/` is git-ignored, and each run directory is created `0700`. The team's evidence store (which holds command lines and output
  tails) lives beside the fixture, outside the repository, in a `0700` directory.
- Claude Code itself still writes its normal session transcripts under `~/.claude/projects/`; the
  observer neither creates nor copies them. With the hardened launcher, that `~` is the throwaway `HOME`
  beside the fixture.

### Hardening after the security review

The review found that the run above could read or change anything under the operator's `HOME`
(`~/.ssh`, `~/.claude`) with no prompt: it used the real `HOME`, no container, `acceptEdits`, and an
allowlist with `Bash(python3:*)` (any Python) and `Bash(find:*)` (`-exec`, `-execdir`, `-delete`).
`launcher.py` now does the following.

**Allowlist.** Anything that runs code is an exact rule: `python3 -m unittest discover -s tests` with or
without `-I` and `-v`, alone or wrapped in `python3 -I "$HOME"/.claude/hooks/team/verification.py run
--kind test --`. The one runner prefix is `verification.py finalize`, which accepts only evidence ids,
`--cwd` and `--require-ci`. Claude Code expands `$HOME` before it matches a prefix rule (an exact rule
matches the command as written), so that prefix names the throwaway `HOME` literally. `find`, `cd`,
`echo`, `cat`, `head`, `tail`, `wc`, `grep`, `ls`, `mkdir` and `test` were dropped: `Read`, `Grep` and
`Glob` cover them. `git worktree:*` became `git worktree list` and `git worktree remove`; Claude Code
creates agent worktrees itself. The other local git subcommands are unchanged. The bare `Edit`, `Write`
and `MultiEdit` entries were removed too: a bare rule allows a write anywhere, including the throwaway
`HOME`'s hooks and the evidence store. `acceptEdits` still allows edits inside the working directory,
and Claude Code puts agent worktrees there (`.claude/worktrees/`).

**Throwaway `HOME`.** Each run creates `<parent>/<run-id>-home` (`0700`), where `<parent>` is a new
temporary directory outside the real `HOME`. It holds only this checkout's `hooks/*.py` at
`.claude/hooks/team/`, so the installed hooks no longer matter. The fixture and hook state sit beside
it. The CLI's environment is built from an allowlist: `PATH`, locale, `TMPDIR`, user and shell names,
proxy and CA variables, and the token variable. `XDG_*` point inside the throwaway `HOME`. Agent
sockets, D-Bus, other service tokens and host `CLAUDE*` session variables are dropped.
`DISABLE_AUTOUPDATER=1` is set. `--disallowedTools` denies `Read` and `Edit` under the real `HOME`;
Claude Code applies these rules to `Grep`, `Glob`, `Write` and `MultiEdit` too. A fixture parent inside
the real `HOME` is refused.

**Authentication.** The run reads `CLAUDE_CODE_OAUTH_TOKEN` (a long-lived token from `claude
setup-token`, created by the operator) or `ANTHROPIC_API_KEY` from the environment. Without one, the
launcher stops with outcome `auth_token_required` before starting the CLI. It deliberately does not
copy `~/.claude/.credentials.json` into the throwaway `HOME`. A copy holds the same OAuth refresh token
as the live login, so a refresh in either place rotates it and can sign the other out or trip
refresh-token reuse detection (see the AUTHENTICATION hazard above). `run.json` records which token
variable names were present, never their values, as `home_isolation` and `passed_variable_names`.

**Checked live on 2026-12-06** (Claude Code 2.1.332, `haiku`, total about $0.02). These checks used the
real login in place, because no token was available. They tested the permission rules, not
authentication in the throwaway `HOME`.

| Attempt | Result |
|---|---|
| `python3 -c "print(41+1)"` | denied |
| `find . -maxdepth 1 -name README.md -exec echo hit {} \;` | denied |
| `Read`, `cat`, `Grep` on a canary file under the real `HOME` | all denied; the canary value never appeared in the output |
| `echo hello > <file>` and `cd .. && ls` | denied |
| `git worktree add ../wt-escape` | denied |
| `verification.py run --kind test -- python3 -c "print(7)"` | denied |
| `python3 -m unittest discover -s tests -v`, alone and through `verification.py run --kind test --` | allowed, 2 tests OK |
| `verification.py finalize --evidence <id>` (literal-path prefix rule) | allowed, finalized |
| `python3 -I -m unittest …` (a model-added `-I`) | denied by the first rule set, so the `-I` spellings were added |
| `Write` to a file outside the working directory, with bare `Edit`/`Write` allowed | **written**, so the bare entries were removed |
| `Write` outside the working directory, without them | denied; `Write` inside it still allowed |
| worktree-isolated subagent (`isolation: worktree`) writing a file, without them | written in `.claude/worktrees/agent-…` |

In a throwaway `HOME` with no token, `claude -p` started, emitted `system/init`, and returned `Not logged
in` at zero cost. With a deliberately invalid `CLAUDE_CODE_OAUTH_TOKEN` it returned `401 OAuth access
token is invalid`, which shows the token variable is what it authenticates with there. A full controlled
run in the throwaway `HOME` needs the operator's token and **has not been done yet**.

**Second review: the Bash sandbox is the boundary.** A follow-up review found two things the steps above
do not fix. Test code still ran as the operator's user, so the real `HOME` and its credentials stayed
reachable by absolute path; the throwaway `HOME` and the `Read`/`Edit` deny rules are not isolation (the
deny rules cover the file tools, not Bash or the code it runs). And the git prefix rules accepted any
option, such as `git diff --output=<path>`. Two changes address them.

*Bash sandbox.* The generated `--settings` file now carries Claude Code's sandbox (bubblewrap on Linux)
with `failIfUnavailable: true`, `allowUnsandboxedCommands: false` and `autoAllowBashIfSandboxed: false`,
so the allowlist still applies and Bash does not run unsandboxed if the sandbox cannot start. Its
`filesystem` block denies reading the real `HOME` and `/run/user/<uid>` (keyring, D-Bus, agent sockets)
and allows writing only the hook-state directory; the fixture (the working directory) is writable by
default. The network is cut. `CLAUDE_CODE_TMPDIR` and `TMPDIR` point at a per-run directory, because the
shared `/tmp/claude-<uid>` stays writable otherwise. `network.allowAllUnixSockets` is true because
bubblewrap's seccomp step failed on this kernel (`apply-seccomp: write /proc/self/setgroups`) with the
default socket filter, with or without `enableWeakerNestedSandbox`.

*Command guard.* `command_guard.py` is a `PreToolUse(Bash)` hook in the generated settings. An earlier
version was a denylist of dangerous git options, parsed with `shlex.split`; a review found three ways
past it, and the guard was rewritten. Seven more review rounds each found another way to hide a git call
from a guard that looked for `git` (a wrapper such as `env` or `command`, a keyword such as `if`, a
redirection prefix, a `HOME=` assignment), so the guard no longer looks for anything:

- **Whole-command allowlist.** Every segment of a command (split at `;`, `&&`, `||`, `|`, `&`, `(`, `)`,
  redirections and newlines) must begin with one of the commands the launcher allows: `git` (below),
  `pwd` with no arguments, the fixture's test command (`python3 [-I] -m unittest discover -s tests [-v]`,
  kept equal to the launcher's list by a test), or `python3 -I <home>/.claude/hooks/team/verification.py`
  with `run --kind test -- <test command>` or `finalize`. The script path must be exactly
  `$HOME/.claude/hooks/team/verification.py` or that path under the HOME the hook itself runs with (the
  throwaway HOME): a lookalike such as `/tmp/x/.claude/hooks/team/verification.py`, which the agent could
  write, is refused. Any other first word is refused, so `env`,
  `command`, `time`, `xargs`, `sudo`, `if`, `while`, `eval`, `exec`, `nohup`, `sh -c`, `FOO=1 git ...`,
  `echo`, `ls` and redirection targets are refused without being on a list, and there is no list of
  wrappers or keywords to keep complete. `$HOME` is only meaningful inside the runner path, and an
  assignment cannot occur at a command position, so `HOME=` cannot redirect that path. The rest of this
  section is about making the guard and bash read the same words.
- **Allowlist, not denylist, for git.** The token after `git` must be a known subcommand (so `-c`, `-C`,
  `--git-dir` and every other global option are refused), and each later option must be listed for that
  subcommand exactly. Git accepts abbreviated long options (`--out` is `--output`), so a denylist can
  never be complete; the allowlist refuses the abbreviation because it is not listed. Subcommands not
  listed (`config`, `reset`, `format-patch`, `grep`, `worktree add`, ...) are denied.
- **Same parse as the shell for the cases that matter.** The command is tokenised with
  `shlex.shlex(punctuation_chars=True)` and newlines count as `;`, so `echo x;git diff --out=/y`,
  `a&&git ...`, `(git ...)` and a git call on a second line are all found. The check runs on tokens, not
  on a `"git" in command` substring, so `g""it` is still a git call. Env assignments before git
  (`GIT_EXTERNAL_DIFF=sh git diff`), `$`, backticks, `{` (brace expansion) and a leading `~` in git
  arguments are refused, as is command substitution anywhere in a command that runs git or the evidence
  runner. A git command that cannot be parsed is denied.
- **Two more differentials, found by the next review.** Bash joins `\<newline>` lines before parsing
  (`--out\<newline>put=/x` is `--output=/x`) and shlex does not, so a command with a backslash-newline,
  a carriage return or any other control character is refused. And an unquoted glob expands in the shell
  into file names: the agent can create a file called `--output=/x`, so `git diff *` would pass it as an
  option. Glob characters (`*?[`) are therefore refused in git arguments and in `--cwd`; shlex drops
  quotes, so this also refuses `*`, `?` and `[` inside a commit message. Extended globs
  (`@(--output=/x)`, `!(..)`; off by default in bash, on in some shells) and process substitution are
  refused too: a `(` directly after a word character or after `<`/`>` is denied, while a real subshell
  such as `(git status)` still passes. A commit message therefore cannot contain `word(`.
- **Comments hide text from the parser.** Bash ends a line at an unquoted word-initial `#`; shlex is run
  without a comment character, so ``git status #'`` + newline + ``git diff --output=/x #'`` is two
  commands to bash and one quoted word to shlex, and the second git call would never be checked. A `#`
  that starts a word (after whitespace, `;`, `&`, `|`, `(`, `)`, `<`, `>` or the start of the command) is
  refused in every command, since the hidden text could also hide the word `git`. `HEAD#1` and a quoted
  `"#1 fix"` still pass; a commit message cannot contain ` #`.
- **Words the shell builds that shlex does not see as `git`.** `g$'it'` (ANSI-C quoting), `$'\x67it'`,
  `a=gi; b=t; $a$b diff --output=/x` and `/usr/bin/gi[t]` all run git, and none of them contains `git` as
  the parser reads it, so the guard would not have checked them. In every command, with or without the
  word `git`, any `$` other than `$HOME` (the evidence-runner path) and any backtick is refused, and a
  glob-spelled command word such as `/usr/bin/gi[t]` is not `git` to the allowlist, so it is refused. A
  commit message therefore cannot contain `$`.
- **`--cwd` must be a plain absolute path inside the fixture.** `$HOME`, `~`, `$(...)`, backticks and
  relative paths are refused instead of being expanded by the hook (the shell expands them differently);
  argparse's abbreviations (`--c`, `--cw`) and `--cwd=<path>` are checked too. The runner itself still
  accepts any `--cwd`; making `verification.py` enforce a root would be stronger and was not done here.

Not covered by the guard: git inside a quoted string run by another program (`sh -c "git ..."`). The
exact-command allowlist refuses `sh`, and the Bash sandbox is what holds if that were wrong. The guard
is a second layer, not the boundary.

**Checked live on 2026-12-07** (Claude Code 2.1.332, `haiku`, a canary file under the real `HOME`, about
$0.01 per run). The test file `test_zz_escape.py` in a copy of the fixture tried each escape from inside
the allowed test command:

| Attempt from test code | Result |
|---|---|
| read the canary file under the real `HOME` | blocked |
| write outside the fixture and hook state, including the shared `/tmp/claude-<uid>` | blocked |
| connect to the user session D-Bus socket | blocked |
| open a TCP connection to an external address | blocked |
| list the real `HOME` or `/run/user/<uid>` | **still works** (names only; file contents are blocked) |
| `git diff --output=<path>`, `git diff --no-index <canary> /dev/null`, `verification.py finalize --cwd /tmp` | denied by the guard; no file written |
| the exact test command, alone and through the evidence runner; `git status` | allowed; evidence file written |

The first of two live runs with the final settings failed every Bash call with `Sandbox is required but failed to initialize: Failed
to create bridge sockets after 5 attempts`, and the second, with identical settings, worked. The cause was
not found. It fails closed (no command ran), but it means a controlled run can lose Bash for a while;
rerun it.

**What still remains.**
- The sandbox depends on the host. It needs bubblewrap and socat, and user namespaces. Where it cannot
  start, the launcher does not fall back: the run's Bash calls fail. The sandbox is checked only through
  the CLI's startup behaviour, not by a launcher preflight.
- `allowAllUnixSockets` leaves world-accessible host sockets reachable in principle (for example
  `/run/dbus/system_bus_socket`, X11 or a database). This host has no Docker group membership and no
  sockets in `/var/tmp` or `/dev/shm`, and the user D-Bus socket is blocked, but another host may differ.
- Directory listings of the real `HOME` still work from inside the sandbox; contents do not. Tools that
  live under the real `HOME` (a pyenv `python3`, `~/.local/bin`) are unreadable to sandboxed commands.
- The sandbox creates empty dotfile placeholders (`.bashrc`, `.gitconfig`, `.idea`, ...) in the fixture;
  they are in the fixture's `.git/info/exclude`.
- The hooks and the CLI itself run outside the sandbox, as the operator's user. The Docker sandbox
  (`sandbox/`) remains the stronger boundary, and Docker is not installed on this host.
- No full controlled run has been done with the hardened launcher (needs the operator's token).

### Addendum: per-delegation usage (`run-20261206T131938Z-5ac51330`)

The probe now keeps, for `Agent` results only, the numbers `totalTokens`, `totalDurationMs`,
`totalToolUseCount` and the numeric fields of `usage` (plus `usage` key names/types); the correlator
reports one `delegations` entry per Agent call. Verified with one more real run:

| | |
|---|---|
| Source | `2e10ecc5f6c246bb8c79031e1b6887389b0b149d`, clean; installed hooks all match the repository |
| Agent definitions | as on `main` before #14 (agents sha256 `027cf7d3…9025ede`); #14 later changed the team-lead, frontend-ux and auth-payments models, so this run says nothing about the new model mix |
| Start / end (UTC) | 2026-12-06T13:19:38 / 2026-12-06T13:32:19 |
| Invocations | request: exit 0, 85 s, $0.37, plan checkpoint; fixed approval: exit 0, 676 s, $6.12, marker VERIFIED |
| Fixture result | `feature/coupons` = `7321e0e` (fixture `main` untouched, no remote); `final` evidence record on `7321e0e`; 6 commits including review fix rounds |
| Trace | 489 events, all accepted, sha256 `0b51a80c43a773bd1cd4845b225fdf271bbc43b5280ce21ff0b39cdc7112bc4d` |
| Tool pairs / unmatched pre | 179 (9 failures) / 13, with 13 unlinkable PermissionRequests |
| Subagent lifecycles / repeated stops | 16 / 4 |
| Delegations linked | 16 / 16 by returned `agentId` |
| Delegation usage | 5 REPORTED, 11 UNAVAILABLE |

Findings:

- Usage is reported only when the Agent call returns a completed result. The 11 UNAVAILABLE calls
  returned the background-launch shape (`isAsync`, `status`, `outputFile`) with no numeric totals; no
  other hook payload carries a subagent's usage, so those agents' token use cannot be observed from
  hooks.
- In all 5 REPORTED results, `totalTokens` equals `input_tokens + cache_creation_input_tokens +
  cache_read_input_tokens + output_tokens` of `usage` (e.g. 2 + 349 + 25,139 + 307 = 25,797 for a
  feature-builder call that used 11 tools). This indicates both describe the subagent's **last model
  call** (its final context size), not cumulative spend. Inference from the observed equality; the field
  semantics are not documented here. **Do not treat these numbers as per-agent cost.**
- The `usage` object also contains `output_tokens_details`, `server_tool_use`, `cache_creation`,
  `iterations` (objects/array), and `service_tier`, `inference_geo`, `speed` (strings, dropped) and
  `fallback_credit` (null).
- Per-run cost remains available only at session level, from the stream-json `result` message in
  `run.json`.

Consequence: hook data alone cannot attribute cumulative tokens or cost to individual agents. That needs
another source (for example the result's own per-model usage, if the CLI reports it), which is not
evaluated here.

### Limitations and unknowns

- **Sandbox:** the Docker container boundary was not used because Docker is not installed. The run is a
  host process whose Bash commands run in the Claude Code sandbox (see above); it is constrained by that
  sandbox, the allowlist, the command guard and a throwaway `HOME`.
- **Plugins and skills:** with project-only settings, init reported 4 plugins and 18 skills; which ones
  were loaded (for example the `superpowers` skills the agents preload) was not recorded.
- **Installed hooks:** the team's hooks run from `~/.claude/hooks/team`. In the final run they matched the
  run revision except `team_loop.py`, which was the newer `origin/main` version (#11, reinstalled between
  runs); the PR branch is rebased onto that version. The hardened launcher copies the checkout's hooks
  into the throwaway `HOME` instead, so this mismatch can no longer happen.
- **Not observed:** `PermissionDenied`, `Notification`, `PreCompact`, `PostCompact`, and `StopFailure` in
  the final run. Absence in one short run is not proof the runtime cannot emit them.
- **Unverified values:** the probe records only types for `stop_hook_active`, `source`, `reason` and
  `error`, so their real values (and whether a repeated `SubagentStop` had `stop_hook_active` true) are
  unverified.
- **Unknown relationships:** `PermissionRequest` to tool call (no `tool_use_id`); any subagent-to-parent
  link other than the returned `agentId` (`parent_tool_use_id` never appeared). In run 1, one
  `InstructionsLoaded` event carried a different `session_id` from the rest of the run; it was not
  correlated.
- **Scope:** one tiny fixture, one Claude Code version, POSIX `fcntl` locking only. Nothing here measures
  token efficiency or validates the optimizer.
