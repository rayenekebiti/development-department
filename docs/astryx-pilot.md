# Astryx pilot for `frontend-ux`

Astryx is an optional design-system toolchain, not a replacement for the
`frontend-ux` agent. Use this pilot before changing that policy or making the
plugin part of the default install.

## Compatibility gate

Astryx is currently Beta and requires React 19 or later. Run the pilot only in
greenfield React 19 apps or existing apps that already use Astryx. Existing
non-Astryx applications must keep their current component and styling stack.

## Controlled comparison

Use the same model, effort, task text, acceptance criteria, and starting commit
for both arms. Give each run an isolated worktree.

- **Control:** the base `frontend-ux` agent, without the Astryx plugin.
- **Candidate:** this branch's `frontend-ux`, with the Astryx plugin and the
  project-local CLI installed.

Do not compare a greenfield Astryx scaffold against an existing app with a
different design system; that measures the starting material, not the agent.

## Tasks

Include at least one of each:

1. A data-table page with loading, empty, error, and long-content states.
2. A validated form with keyboard flows and announced errors.
3. A navigation/detail workflow with dark mode and reduced motion.
4. A modification to an existing Astryx page that must reuse its components.

Run each task more than once when judging consistency. Record failures instead
of discarding them.

## Measurements

| Area | Evidence |
|---|---|
| Acceptance | Each requirement marked pass/fail against the running app |
| Visual quality | Same screenshots and a blind reviewer rubric for both arms |
| Accessibility | Keyboard pass, accessibility-tree checks, contrast, labels, focus, touch targets |
| Responsive behavior | 320px overflow check plus screenshots at 375, 768, and 1440px |
| Correctness | Build, tests, types, lint, and browser console output |
| Reuse | Components reused, new components introduced, and custom CSS added |
| Efficiency | Wall time, input/output tokens, model cost, and correction turns |

Retain raw command output and final diffs. A successful screenshot does not
cancel a failed build, an accessibility defect, or an unmet requirement.

## Decision

Adopt the optional integration only if the candidate improves consistency or
delivery time without reducing acceptance, accessibility, responsiveness, or
project fit. Keep the plugin opt-in unless results cover the repository's
supported project types. Full replacement of `frontend-ux` requires a separate
proposal and evidence that the replacement covers planning boundaries,
project-specific implementation, browser verification, and team reporting.
