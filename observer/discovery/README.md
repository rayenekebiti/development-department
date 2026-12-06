# Hook-payload discovery probe

`probe.py` is temporary, standard-library-only instrumentation for one controlled Claude Code workflow. It is not a production observer or a permanent trace schema.

## Collection boundary

Each input payload produces one JSON object containing:

- a random discovery event UUID, UTC observation time, and lock-serialized append sequence;
- the hook event name when present;
- top-level payload key names and JSON value types;
- explicitly allowlisted session, agent, delegation, and tool identifier values when present at the top level;
- the tool name when present;
- for `tool_response`, only its JSON type, immediate object key names/types, array item types, and explicitly allowlisted agent/tool correlation identifiers;
- the numeric `duration_ms` of a tool event, when present;
- for an `Agent` result only, the numbers `totalTokens`, `totalDurationMs` and `totalToolUseCount`, the
  numeric fields of `usage`, and the key names/types of `usage` (text values are dropped);
- probe status and a fixed error category.

Prompts, reports, transcript path values, tool arguments, commands, source files, environment values, and general tool result values are never written. Invalid JSON and non-object JSON are recorded only as fixed error categories. The probe always exits 0 and emits no hook protocol output. A storage failure is attempted again in a sibling `.errors.jsonl` file using the same sanitized record.

The append sequence is the order in which concurrent probe processes acquired the output file lock. It is not an event-causality, session, agent, or delegation identifier. Storage uses POSIX `fcntl` advisory locking.

## Test

```sh
python3 -m unittest discover -s observer/discovery/tests -v
```

Tests use temporary directories and never invoke Claude or access the network. `tests/test_real_schema.py` uses synthetic payloads shaped like the fields observed in the controlled run; they are not real traces.

## Controlled run, diagnostics and correlation

`launcher.py` runs one controlled `team-lead` workflow headlessly (`claude -p`, stream-json):

- it copies `fixture/` into a fresh, committed repository in a new `0700` temporary directory outside
  `HOME` (override with `CLAUDE_DISCOVERY_FIXTURE_PARENT`, which must also be outside `HOME`) and adds
  this checkout's `agents/*.md` as project agents;
- it loads only project settings plus a generated `--settings` file: the probe on every hook event and
  the repository's `settings/settings-snippet.json` hooks and `worktree.baseRef`, unchanged;
- every Bash command, test code included, runs in Claude Code's **Bash sandbox** (bubblewrap), enabled
  fail closed in the generated settings: the real `HOME` and `/run/user/<uid>` are unreadable, writes go
  only to the fixture and the hook state, the network is cut, and `CLAUDE_CODE_TMPDIR`/`TMPDIR` are a
  per-run directory. If the sandbox cannot start, Bash does not run. This is the only filesystem
  boundary; it needs bubblewrap, socat and user namespaces on the host;
- around it: a **throwaway `HOME`** beside the fixture that holds only this checkout's `hooks/*.py` at
  `.claude/hooks/team/`, an environment built from an allowlist (`PATH`, locale, proxy and CA variables,
  the token variable; `XDG_*` inside the throwaway `HOME`; no `SSH_AUTH_SOCK`, D-Bus, other tokens or host
  `CLAUDE*` session variables) and `--disallowedTools` denying `Read`/`Edit` (so `Grep`/`Glob`/`Write`)
  under the real `HOME`. These change `$HOME` and what is inherited, and cover the file tools; they do not
  isolate Bash;
- `command_guard.py`, a `PreToolUse(Bash)` hook, is a whole-command allowlist: every segment of a command
  (after `;`, `&&`, `|`, a newline, ...) must start with git, `pwd`, the fixture's test command or the
  evidence runner, and nothing else passes (wrappers, keywords, assignments, redirections, `sh -c`). Git
  needs a known subcommand and only options listed for it, so `--output`, `-c`, `--ext-diff`,
  `--no-index` and abbreviations such as `--out` are refused; the runner takes only
  `run --kind test -- <test command>` or `finalize`, and `--cwd` must be absolute, free of shell
  expansion and inside the fixture;
- it authenticates with `CLAUDE_CODE_OAUTH_TOKEN` (create one with `claude setup-token`) or
  `ANTHROPIC_API_KEY` from the environment and stops before starting the CLI if neither is set. It never
  reads or copies the operator's login file (a copied OAuth refresh token can rotate under the real one);
- hook state goes to `TEAM_LOOP_STATE_DIR` / `CLAUDE_TEAM_EVIDENCE_DIR` beside the fixture, outside the
  repository; permission prompts are denied (`--permission-prompts none`) and each invocation is capped
  by `--max-budget-usd`, a timeout and an explicit `--allowedTools` list in which anything that runs
  code is an exact command (the fixture's test command, alone or through the evidence runner),
  shell access is limited to local git subcommands, and there is no bare `Edit`/`Write` rule, so edits
  stay inside the fixture (and its agent worktrees) where `acceptEdits` allows them;
- it sends the request, then one fixed plan-approval reply when the team lead's last line asks for the
  user, at most three invocations in all.

Run directories (`runs/<run-id>/`) hold only `run.json` (fixed stages, exit codes, counts, hashes,
allowlisted init/result fields), `events.jsonl`, `correlations.json` and the generated settings.
Model output, prompts, tool input/output and stderr text are read in memory and never written.

```sh
export CLAUDE_CODE_OAUTH_TOKEN=...   # from `claude setup-token`
python3 -I observer/discovery/launcher.py
```

`correlate.py` reads a sanitized trace and writes relationships, unresolved items and a `summary` of
counts. It pairs `PreToolUse` with `PostToolUse` or `PostToolUseFailure` by session, agent and tool-use
ID; pairs one `SubagentStart` with every `SubagentStop` of the same session and agent ID (a blocked stop
repeats); and links a delegation only through a parent tool-use ID or the `agentId` returned by the
Agent tool. Each Agent call also gets a `delegations` entry with the numeric usage its own result
reported (`REPORTED`) or `UNAVAILABLE`, for example when the agent was launched in the background; its
agent type comes only from the `SubagentStart` whose `agent_id` matches the returned `agentId`. In Claude Code
2.1.332 `totalTokens` equalled the sum of the `usage` token fields in every observed result, which
indicates both describe the subagent's last model call, not its cumulative spend; do not sum them as cost. Missing, duplicate and unlinkable records stay `UNAVAILABLE` or `AMBIGUOUS` and are counted,
as are malformed trace lines and `PermissionRequest` events (which carry no `tool_use_id`). Timestamps
and append sequences never establish identity or causality.

```sh
python3 -I observer/discovery/correlate.py observer/discovery/runs/<run>/events.jsonl \
  > observer/discovery/runs/<run>/correlations.json
```

## Controlled-run artifacts

Generated files under `observer/discovery/runs/` are ignored by git. The controlled run does not run
`install.sh` or modify global Claude settings. The run record is in `CONTROLLED_RUN.md`.
