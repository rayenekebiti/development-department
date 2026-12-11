# Agent Models & Effort Configuration

> **Notes:**
> - Antigravity (`agy`) agent frontmatter `model:` accepts only 4 tier aliases (`flash_lite`, `flash`, `pro`, `inherit`); raw model names cause the loader to skip the agent.
> - CLI session effort levels (`agy --effort`) are: `none`, `low`, `medium`, `high`, `xhigh`, `max`.
> - Effort policy: `low` for routine routing, read-only search, mechanical renames, and test writing; `medium` for planning, implementation, security, and review. No `high` by default to curb thinking-token burn.

| Agent | Role | Claude Model | Current agy Tier | Desired Model | Desired Effort | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `team-lead` | Coordinator / main session | `sonnet` | `flash` | | `low` | Routine delegation & state routing |
| `feature-planner` | Architecture & step planning | `opus` | `pro` | | `medium` | Capped from `high` to curb thinking tokens |
| `codebase-scout` | Fast read-only code search | `haiku` | `flash_lite` | | `low` | Fast search; minimal reasoning needed |
| `boilerplate-renamer` | Mechanical renames/moves/scaffolds | `haiku` | `flash_lite` | | `low` | Zero-logic mechanical edits |
| `feature-builder` | Application logic implementation | `sonnet` | `flash` | | `medium` | Capped from `high` to curb thinking tokens |
| `frontend-ux` | UI, styling, accessibility | `sonnet` | `flash` | | `medium` | UI & WCAG 2.2 AA implementation |
| `test-writer` | Coverage, edge cases, E2E tests | `sonnet` | `flash` | | `low` | Follows existing test patterns & criteria |
| `auth-payments` | Identity, access, Stripe/webhooks | `opus` | `pro` | | `medium` | High-stakes auth & payment logic |
| `code-reviewer` | Final diff correctness review | `opus` | `pro` | | `medium` | Diff-focused correctness review |
| `security-reviewer` | Final diff vulnerability review | `opus` | `pro` | | `medium` | Capped from `high` to curb thinking tokens |
