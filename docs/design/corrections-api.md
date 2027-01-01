# Corrections and contradictions API (Kata 2302)

Completes the corrections surface of `librarian-mcp` over the durable `claim-corrections` and
`agent-contradictions` stores. Synthetic examples only.

## Read-only `corrections` lookup

`corrections(locator?, path?, status?, after?, limit?, max_output_chars?)` is always listed on `stdio` and
`streamable-http`, read-only, and backed by `context-index corrections` (`tools/context_index/corrections.py`
`lookup`). It lists the durable records of the store in store order, paged by `after`/`next_after`:

- `status` is `open`, `resolved` or `all`; a confirm or retract row reports `resolution`.
- Each opening row carries `drift` (and `relocated_to`) for where its quoted claim sits in the current index, using
  the same placement rules as the inline overlay on `get`/`search`.
- Each row carries `attribution {origin: claim-correction, who, when, status, source_verified: false, handling}`
  and the response carries the store `notice` and `index_published_at`; free text is recorded data, not source text.
- It refuses a stale whole index like the other published reads, and an output over `max_output_chars` is refused,
  never truncated. An absent store reads as `store: absent` with no records.

Tests: `tests/test_corrections_lookup.py`, `tests/test_corrections_mcp.py`.

## Pinned external source citations

A durable correction's `source.type` may also be `code_commit`, `cloud_runtime` or `collector_receipt`, with the
pinned reference in `source.locator` (`repo@<40 or 64 hex>:path[#Lstart-Lend]`, or one snapshot or receipt ID), checked
by the same `check_source_ref` the contradictions use. `receipt_id` and the question fields stay null. No stored field
changed, so the `claim-correction-v1` contract hash, the DDL and every existing store, backup and audit verify
unchanged; a toolkit older than this change refuses a store holding such a record (fail closed) rather than
misreading it. `contradictions promote` cites the contradiction's own pinned commit, runtime snapshot or collector
receipt when no `--source-type` is given, as it already did for a `corpus_document`; a `human_answer` still needs its
question and answer.

Tests: `tests/test_corrections_sources.py`.

## Opt-in operator tools

`--operator-writes --operator-actor <name>` adds `record_correction`, `resolve_correction`,
`disposition_contradiction` and `promote_contradiction` (`retracted` is an outcome of the disposition tool). They are
separate from the agent `--correction-writes` flag: neither enables the other, and without `--operator-writes` no
operator tool is listed or callable.

- Each change is attributed to `operator:<name>` from the server configuration; a caller cannot choose the actor.
- `--audit-log` is required (and so is `--agent-label`, which names the audit file); on `streamable-http` the server
  refuses to start without bearer-token or proxy authentication, even with `--insecure-no-auth`.
- They run the same CLIs an operator runs by hand (`tools.review_events.corrections` and `.contradictions`), so
  verification, the `daily` pre-write snapshot, request idempotency and every refusal are unchanged. The server reads
  the correction store's state token itself, so a write is never blind, and a stale or missing store is refused.
- Receipts carry identifiers and state only, never the submitted text. `--max-output-chars` must be at least 60000 so a
  receipt always fits.

Tests: `tests/test_operator_mcp.py`.

## Silver targets and surfacing

- **Targets.** `propose_correction`, `record_correction` and the `contradictions propose` / `corrections record` CLIs take
  `silver_id` (a node or edge ID from `silver_context`, `silver_work_items` or `silver_graph`) instead of `locator`. The
  server resolves it from the last published projection (`silver.target_locator`) to the indexed line that node or edge
  cites, refuses an unknown ID, a work-item revision, or a withheld node or edge (cited source changed, superseded or
  deselected), and then checks the quoted claim and `source_hash` at that line like any other. Only the indexed locator
  is stored, so no durable contract, hash or schema changed and a record survives a projection rebuild. A `locator` given
  with a `silver_id` must be the line the ID cites.
- **Surfacing.** Every node and edge of the three Silver queries carries `contradictions`: the active (unreviewed or
  routed) `agent-contradiction` entries placed on its evidence, with `authority_relation`, `guidance`, `source`,
  `actor`, `disposition`, `handling` and the untrusted-text wrapping of the contradicting source's
  `observed_behavior` (and of the quoted `claim` in the MCP response). They never lower confidence. They are read
  from the live contradiction store, not the projection, so recording or disposing of one needs no `silver build`, and
  the result's `state_token` covers the store so a continued page refuses after a change.

Tests: `tests/test_silver_targets.py`, `tests/test_silver_mcp.py`.
