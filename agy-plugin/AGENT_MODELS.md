# Agent Models & Effort Configuration

> **Notes:**
> - Antigravity (`agy`) agent frontmatter `model:` currently accepts only 4 tier aliases (`flash_lite`, `flash`, `pro`, `inherit`); passing raw model names (such as `neon` or `gemini-4-flash`) causes the loader to skip the agent.
> - CLI session effort levels (`agy --effort`) are: `none`, `low`, `medium`, `high`, `xhigh`, `max`.
> - Fill in the **Desired Model** and **Desired Effort** columns below and tell the agent to apply them.

| Agent | Role | Claude Model | Current agy Tier | Desired Model | Desired Effort | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `team-lead` | Coordinator / main session | `sonnet` | `flash` | |`medium`| |
| `feature-planner` | Architecture & step planning | `opus` | `pro` | |`high` | |
| `codebase-scout` | Fast read-only code search | `haiku` | `flash_lite` | |`medium` | |
| `boilerplate-renamer` | Mechanical renames/moves/scaffolds | `haiku` | `flash_lite` | |`medium` | |
| `feature-builder` | Application logic implementation | `sonnet` | `flash` | | `high`| |
| `frontend-ux` | UI, styling, accessibility | `sonnet` | `flash` | | `medium`| |
| `test-writer` | Coverage, edge cases, E2E tests | `sonnet` | `flash` | |`medium` | |
| `auth-payments` | Identity, access, Stripe/webhooks | `opus` | `pro` | | `medium`| |
| `code-reviewer` | Final diff correctness review | `opus` | `pro` | | `medium`| |
| `security-reviewer` | Final diff vulnerability review | `opus` | `pro` | |`high` | |
