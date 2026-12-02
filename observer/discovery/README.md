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
- probe status and a fixed error category.

Prompts, reports, transcript path values, tool arguments, commands, source files, environment values, and general tool result values are never written. Invalid JSON and non-object JSON are recorded only as fixed error categories. The probe always exits 0 and emits no hook protocol output. A storage failure is attempted again in a sibling `.errors.jsonl` file using the same sanitized record.

The append sequence is the order in which concurrent probe processes acquired the output file lock. It is not an event-causality, session, agent, or delegation identifier. Storage uses POSIX `fcntl` advisory locking.

## Test

```sh
python3 -m unittest discover -s observer/discovery/tests -v
```

Tests use temporary directories and never invoke Claude or access the network.

## Step 2 diagnostics and correlation

`launcher.py` runs the disposable fixture and records only fixed launcher stages, hook event names/counts, and sanitized startup-error categories. Set `CLAUDE_DISCOVERY_RUN_DIR` to an ignored per-attempt directory. Terminal text is inspected in memory for fixed patterns and is never persisted.

`correlate.py` reads a sanitized event JSONL file and writes sanitized JSON relationships. It pairs Pre/Post tool calls by session, agent, and tool-use ID; matches subagent lifecycle events by session and agent ID; and links delegations only through a parent tool-use ID or an allowlisted returned agent ID. Missing and duplicate matches remain `UNAVAILABLE` and `AMBIGUOUS`, respectively. Timestamps and append sequences never establish identity or causality.

```sh
python3 -I observer/discovery/correlate.py observer/discovery/runs/<run>/events.jsonl \
  > observer/discovery/runs/<run>/correlations.json
```

## Controlled-run artifacts

Generated files under `observer/discovery/runs/` are ignored by git. The controlled run uses project-only settings in a disposable fixture and a temporary `HOME`; it does not run `install.sh` or modify the developer's global Claude settings. The sanitized capability assessment is in `CONTROLLED_RUN.md`.
