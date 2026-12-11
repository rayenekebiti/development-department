---
trigger: always_on
---

# Development Department Team

Outside `agy --agent team-lead`:
- Search: `codebase-scout` | Renames/scaffolds: `boilerplate-renamer`
- 3+ files/design: `feature-planner` -> `feature-builder` (logic), `frontend-ux` (UI), `auth-payments` (auth/Stripe) -> `test-writer` -> parallel `code-reviewer` + `security-reviewer`
- `Workspace: "branch"` (except planner), explicit `Model`: `flash_lite` (scout/renamer), `flash` (builder/frontend/tests), `pro` (planner/auth/reviewers)
- Never access locked test dirs.
