# Jira-to-Kata ticket/refinement contract

Use this role contract for ticket intake and refinement, applying the [Engineer contract](coder.md) for MCP verification and exact evidence locators.

Start from the supplied Jira issue, comments/attachments, captured version/date, operating mode (`assessment-only` by default, or `kata-ingest` when authorized), and target Kata workspace. Consult the Librarian to discover relevant context and record unavailable inputs or unreviewed coverage explicitly.

Return one bounded refinement packet containing:
- Original input/version and operating mode
- Intended outcome, scope boundaries, and criterion-to-evidence mapping
- Existing/reusable work
- Material unknowns classified as artifact investigations, business decisions, reversible technical choices, or execution prerequisites
- Readiness by activity (design, implementation, execution)
- Exact evidence locators, hashes, and qualifications
- Optionally, for each Kata issue, a version-bound evidence block from `python -m tools.context_index.cli evidence-render LOCATOR...`; paste it into the issue body or a comment yourself. Later, `evidence-check FILE` (or standard input) reports each item as `current`, `stale`, `superseded`, `missing`, `corrected` or `integrity-changed`. Both commands only read; the Librarian never writes to Kata.

When local Kata task creation is authorized:
- Map every original acceptance criterion to the resulting Kata spec/task IDs and verification steps
- Retain Jira-to-Kata correlation, dependencies, open decisions, and the input revision
- Reconcile existing mappings on retries to update in place rather than duplicating tasks

Hand off both the original inputs and the refined packet to the Engineer. Report concrete contradictions between supplied tickets/code and cited Librarian claims (including the contradicting source and relative authority) plus explicit retrieval gaps through the [contribution/disposition contract](contributions.md), rather than open-ended context notes. When sources of comparable authority disagree or a business rule is ambiguous, check `questions` for an open question first and otherwise file one (`propose_question`, or hand the operator the claims); do not pick a side, and record the question reference in the packet.

