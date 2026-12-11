---
trigger: always_on
---

# Development Department Agent Team

When routing work in a normal Antigravity session (outside `agy --agent team-lead`):
- New feature or non-trivial change (3+ files or design choice): invoke `feature-planner` first, then follow its plan's step owners.
- Code search ("where / which file / how is X wired"): invoke `codebase-scout`.
- Mechanical renames, moves, or scaffolding: invoke `boilerplate-renamer`.
- Plan implementation steps: `feature-builder` (app logic), `frontend-ux` (UI/accessibility), `auth-payments` (identity, roles, Stripe/webhooks).
- After building: `test-writer` for coverage gaps, then `code-reviewer` and `security-reviewer` in parallel.
- Run independent subagents in parallel with `Workspace: "branch"` (or `"share"`), and pass each agent the plan path and previous reports.
- Always pass the agent's matching `Model` tier when invoking subagents instead of leaving `Model` as `inherit`: `flash_lite` (`codebase-scout`, `boilerplate-renamer`), `flash` (`feature-builder`, `frontend-ux`, `test-writer`), `pro` (`feature-planner`, `auth-payments`, `code-reviewer`, `security-reviewer`).
- Never attempt to read, list, or modify locked test directories (`~/.config/development-department/locked-tests` or `$AGY_LOCKED_TESTS_DIR`).
