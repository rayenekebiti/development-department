# Step 1 — Empirical hook-payload discovery

## Summary

Implemented an allowlist-only, standard-library discovery probe and 11 focused tests. The probe emits no protocol output, exits successfully on malformed input, serializes concurrent JSONL appends with POSIX file locking, and records only structural metadata plus explicitly allowlisted identifiers.

A complete `team-lead` workflow did **not** occur. The persistent recovery launch exited with code 1 before `SessionStart`; no hook payload was captured and the fixture remained unchanged. Consequently, this report makes no claim about the presence or absence of fields in real Claude Code hook payloads.

## Files changed

- `.gitignore` — excludes generated `observer/discovery/runs/` artifacts.
- `observer/discovery/probe.py` — implements sanitized stdin parsing, allowlisted records, local UUID/timestamps, append sequencing, error categories, and locked JSONL writes.
- `observer/discovery/tests/test_probe.py` — adds 11 standard-library tests for payloads, data minimization, failures, concurrency, and unchanged existing-hook decisions.
- `observer/discovery/README.md` — documents the collection boundary, ordering semantics, test command, and non-production scope.
- `observer/discovery/CONTROLLED_RUN.md` — records the run outcome, observations, limitations, and proposed next step.

No existing agent or hook was changed.

## Fixture and observed request

The disposable repository is `/home/rayene/development-department-hook-fixture`. It contains a frozen `Order` dataclass, two passing standard-library unit tests, no credentials, and no external services. Its baseline command was `python3 -m unittest discover -s tests -v` (exit 0, 2 tests).

The unchanged request asked for a planner checkpoint, builder implementation, independent test-writer additions, correctness and security reviews, and final verification. The feature was optional `Order.total_cents(coupon)` support for `SAVE10`, `TAKE500`, empty coupons, and invalid coupons, using approximately 3–4 changed files and no dependencies or commits.

Project-only settings under the fixture supplied the existing hooks plus the independent discovery command. A temporary `HOME` isolated hook state; the existing Claude login was read without running `install.sh` or changing global settings. No plugin or MCP server was installed.

## Observed hook capabilities

“Not observed” below means that the workflow never reached hook execution. It is **not** evidence that Claude Code lacks the event or field.

| Hook event | Observed? | Session/run ID | Agent identity | Parent/delegation ID | Tool-call ID | Tool result | Important limitations |
|---|---|---|---|---|---|---|---|
| UserPromptSubmit | No | Not observed | N/A | N/A | N/A | N/A | CLI exited before `SessionStart`; payload capabilities unverified |
| PreToolUse | No | Not observed | Not observed | Not observed | Not observed | No | No tool call occurred in the observed fixture |
| PostToolUse | No | Not observed | Not observed | Not observed | Not observed | Not observed | Result structure and nested result identifiers were tested only with synthetic payloads |
| SubagentStop | No | Not observed | Not observed | Not observed | N/A | N/A | No subagent started |
| Stop | No | Not observed | Not observed | N/A | N/A | N/A | No main-agent turn completed |
| SessionStart | No | Not observed | Not observed | N/A | N/A | N/A | Its absence defines the startup boundary; it is not proof that the event is unsupported |
| Other events | None | Not observed | Not observed | Not observed | Not observed | Not observed | Instrumented lifecycle/failure events likewise produced no records |

## Sanitized timeline

```text
launcher start
  → Claude CLI process exited with code 1 after approximately 10.6 seconds
  → no SessionStart discovery event
  → no discovery events.jsonl created
  → fixture files unchanged
```

The ignored `observer/discovery/runs/launcher-status.json` contains only launcher lifecycle booleans, fixed status categories, timestamps, and the exit code. There is no hook-event timeline to represent.

## Correlation findings

### EXPLICIT

None. No hook identifiers were observed.

### INHERITED

Only the launch context is known: the process was launched in the disposable fixture with project-only settings and a temporary `HOME`. This is not a hook-payload correlation.

### AMBIGUOUS

The definitive startup error is unknown. The launcher intentionally retained no raw terminal text, and no hook event established how far initialization progressed. `claude doctor` reached the API endpoint but its separate sign-in connectivity check did not answer within 10 seconds; this is a diagnostic observation, not proof of the launch failure's cause.

### UNAVAILABLE

Session continuity, main/subagent identity, delegation parentage, Pre/Post tool pairing, and actual `PostToolUse` result availability are all unverified empirically. Missing plugins and skills could not be assessed. Parallel-agent ordering was tested synthetically, not observed in a real run.

## Test results

| Command | Exit status | Result |
|---|---:|---|
| `python3 -m unittest discover -s observer/discovery/tests -v` | 0 | 11 tests passed |
| `python3 -m unittest discover -s improve -v` | 0 | 20 existing tests passed |
| `python3 -m unittest discover -s tests -v` (fixture, before launch) | 0 | 2 baseline tests passed |
| `python3 -m json.tool .claude/settings.json > /dev/null` (fixture) | 0 | Project settings parsed |
| `git diff --check` (development checkout) | 0 | No whitespace errors |

The global `/home/rayene/.claude/settings.json` SHA-256 was `58a4edb6856c6da3c44c1ca5145abe41103f9dc835a8bc332ad6c77494aea376` before and after the attempts.

## Limitations

- No complete or partial `team-lead` turn, tool call, delegation, review, or final verification occurred.
- The first temporary-checkout launch produced no events; its launcher was corrected to separate the positional prompt from variadic `--allowedTools`.
- A harness restart then removed the temporary checkout and all artifacts. The work was reconstructed under `/home/rayene` for persistence.
- The persistent recovery launch also exited before `SessionStart`. No further run was attempted.
- The launcher's no-raw-output design did not preserve a definitive startup error category. A future diagnostic launcher should map startup failures to fixed categories without storing terminal text.
- Real payload schemas, result structures, plugin/skill availability, workflow pauses, and concurrent subagent behavior remain unverified.
- The probe uses POSIX `fcntl` locking; Windows locking was not implemented or tested.

## Recommended Step 2

First make startup diagnosable without collecting raw terminal output: record fixed launcher stages (`arguments_parsed`, `settings_loaded`, `session_started`, `first_prompt_submitted`) and fixed error categories, then obtain one successful workflow after the startup blocker is resolved.

Once real payloads exist, use the smallest explicit-identifier graph justified by those observations:

- **Session:** `session_id`.
- **Agent instance:** `(session_id, agent_id)`, with `agent_type` as an attribute.
- **Delegation:** the `Agent` call's `tool_use_id`; link it to a subagent only through an explicit parent ID or an allowlisted returned `agentId` matching the subagent's `agent_id`.
- **Tool call:** `(session_id, agent_id, tool_use_id)`, pairing `PreToolUse` and `PostToolUse` on that exact key.
- **Subagent lifecycle:** match `SubagentStart` and `SubagentStop` by session and agent ID.
- **Observation order:** retain the local UUID and append sequence for ordering only, never as causality or delegation evidence.

Keep unmatched relationships `AMBIGUOUS` or `UNAVAILABLE`; do not promote timestamp proximity to `EXPLICIT`. This model is a proposal only and was not implemented.
