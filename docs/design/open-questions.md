# Open questions and conflict resolution (Kata d6jk)

Descriptive. Audience: operators, subject-matter experts (SMEs) and downstream agents. Synthetic examples only.

`find_conflicts` and `peer-conflict` contradictions say that sources disagree; a human then has to decide. This
capability gives that decision a pending state: an agent files one bounded **question**, readers see that the cited
text awaits a human, and the operator's answer is recorded once and fanned out to the durable stores.

## Store (`question-resolution-v1`)

`<review_events_home>/questions` (`tools/review_events/questions.py`, schema snapshot `tools/schemas/questions.sql`) is
an append-only, hash-chained SQLite store on the shared review-store base, with the same `init`, `status`, `backup`,
`verify-backup` and `restore` commands. It is an `open-questions` row in `tools/stores.py`, so `tools.backups`,
`tools.instance_backup`, `tools.store_audit`, `tools.initialize` and `export_schemas.py` cover it. It changes neither
the review-event contract hash nor `claim-correction-v1`.

- A **question** pins: bounded question text, an optional summary, up to 6 candidate options, 1 to 10 citations, any
  linked active `ctr-…` contradictions and a `task_ref`. A citation is a corpus claim (locator, quoted claim and
  `source_hash`, verified against the fresh index before anything is stored, exactly as for a contradiction) or a
  pinned external reference (`code_commit` as `repo@<full hash>:path`, or `collector_receipt`).
- **Status** moves append-only: `open` to `answered`, `deferred` or `withdrawn`; `deferred` to `answered` or
  `withdrawn`. `answered` and `withdrawn` are final. An answer records `answer`, `answered_by`, `answered_on`
  (`YYYY-MM-DD`, not in the future) and the identifiers of the durable updates it fanned out to.
- **Deduplication:** a question whose cited claims (`(locator, claim_sha256)`), or, if it cites none, whose pinned
  references, overlap an active (open or deferred) question is not stored again; the receipt names the existing
  question under `duplicates`. Retrying the same `request_id` is idempotent; reusing it with other content is refused.

## CLI (`python -m tools.review_events.questions`)

`list`, `propose`, `answer`, `defer`, `withdraw`, `export`. `export` writes a bounded review packet for SMEs: Markdown
(default, every stored text in a fence longer than any backtick run inside it) or `--format json`. It refuses rather
than truncates when over `--max-chars`.

`answer` takes `--actor`, `--request-id` and the answer, then any of `--correct JSON` (repeatable: a
`claim-corrections` record with `--source-type question` citing this answer), `--close-contradictions` (linked
`peer-conflict` contradictions become `promoted` when a correction covers their claim, else `rejected` as resolved
by the answer; other relations are skipped and reported), `--supersede JSON` (a `document-validity` declaration) and
`--card-answer` (a proposed, never approved, `answer-card`). It calls the public functions of those stores and changes
none of their contracts.

**Atomicity.** The stores are separate SQLite files, so the fan-out is a sequence of idempotent batches keyed by
`<request_id>-cor`, `-dspN`, `-val`, `-crd` and finally `-qa` (the `answered` transition naming what was written). All
foreseeable refusals (unknown citation index, missing downstream store, a document that changed since the question,
an invalid supersession) are raised before the first write. A crash between batches leaves the question open;
repeating the same command returns the finished steps' original identifiers and runs the rest. Another request
cannot answer an answered question.

## Reads

- MCP `questions(locator?, receipt?, status="open", task_ref?, after?, limit?, max_output_chars?)` is always listed and
  read-only; question, option and answer text is wrapped as `{untrusted_text: ...}`.
- MCP `propose_question` exists only with `--question-writes --agent-label LABEL` (off by default; needs
  `--max-output-chars` of at least 4000). The actor is the label; each write is idempotent per `request_id` and appears
  in `--audit-log`.
- `get`, `get_many`, `search` and `status` show active questions beside the cited text as `open_questions`
  (`tools/context_index/questions.py`); Silver `context`, `work_items` and `graph` rows carry `open_questions.ids`.
  The overlay never hides text and never lowers a confidence label, and a missing store changes nothing. Silver
  reads the question store live, so a new question shows without `silver build`.

## Tests

`tests/test_questions.py` (store, deduplication, lifecycle, backup, audit, CLI, export and the fan-out including
partial-failure retry), `tests/test_questions_mcp.py` (tools and write gating) and `tests/test_questions_overlay.py`
(`get`, `get_many`, `search`, `status` and Silver).
