# Quality Guidelines

> Code quality standards for backend development.

---

## Overview

<!--
Document your project's quality standards here.

Questions to answer:
- What patterns are forbidden?
- What linting rules do you enforce?
- What are your testing requirements?
- What code review standards apply?
-->

(To be filled by the team)

---

## Forbidden Patterns

<!-- Patterns that should never be used and why -->

(To be filled by the team)

---

## Required Patterns

<!-- Patterns that must always be used -->

(To be filled by the team)

---

## Testing Requirements

<!-- What level of testing is expected -->

(To be filled by the team)

---

## Code Review Checklist

<!-- What reviewers should check -->

(To be filled by the team)

## Holiday console write gates and preview versions

- `/admin/holiday` is the LA management shell. The month API requires the existing LA administrator credential even when employee admission is disabled.
- All LA leave pages use the same administrator login state and expiry as public/annual leave. Verify the actual navigation links in a browser with an active login and check that a fresh or expired login still prompts. Do not infer that write actions are enabled merely because the selected month is open.
- Manual changes require the ledger switch, same-origin writes, and the separate `docs/holiday-manual-adjustment-up.sql` migration. The application bootstrap must not create the administrative tables. Apply the migration only after explicit production authorization and a verified SQLite backup.
- Recompute an adjustment preview inside the write transaction, including the original request states and adjustment revision, not just totals. A reserve followed by a release invalidates the prior preview even when the balance is unchanged. Exact operation-ID retries return the stored outcome; altered inputs conflict. Keep original allocations intact.
- Regrant only from a frozen roster, never rebuild it after cutoff. Keep previous releases for rollback; if manual deltas exist, retain a version capable of reading them.
