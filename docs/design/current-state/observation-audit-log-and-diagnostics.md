## 6. Observation: audit log and diagnostics

- **Diagnostics** (`--diagnostics-log`, off by default): a closed, body-free field
  set. Query text, locators and excerpts are unrepresentable and records that
  contradict themselves are refused. Search is recorded with its absence
  classification (`absent-corpus`, `absent-partial`, `present-uncombined`); `get`
  and `get_many` are recorded only as a bare read count with no locator. No
  read-to-search ratio is reported, because the counts cannot tell an
  unconvincing excerpt from an agent that read enough in the excerpt. Nothing reads
  the log to change selection, ranking or qualification. Evidence:
  `tests/test_retrieval_diagnostics.py` (`test_absence_never_echoes_query_terms_or_source_text`,
  `test_refuses_query_text_and_unknown_fields`, `test_reads_are_counted_but_never_attributed`,
  `test_report_counts_reads_without_deriving_a_ratio`, `test_rejects_unsafe_log_paths`),
  `tests/test_mcp.py::test_diagnostics_*`.
- **Audit log** (`--audit-log [PATH] --agent-label L`, off by default): one record
  per tool call with arguments, full returned text, character count, SHA-256 and the
  locators and record ids mentioned. Files are 0600 in a 0700 directory below the
  ignored `<root>/.local`, opened `O_APPEND|O_NOFOLLOW`, locked and fsynced per
  record. If the record cannot be written the call returns an error and not the
  result. Rotation renames at 64 MiB and never truncates, overwrites or deletes.
  The audit log is never indexed (`.local` is excluded), searched or returned by a
  tool. `librarian-audit report` prints counts and hash mismatches without text.
  Evidence: `tests/test_mcp_audit.py` (about 20 tests, including
  `test_audit_failure_withholds_the_result`, `test_rotation_preserves_every_record_without_overwriting`,
  `test_paths_outside_local_symlinks_and_unsafe_modes_are_refused`); `.local`
  exclusion: `tests/test_workspace.py` (`index.eligible(".local/database.md")` is false).
  The diagnostics log and the audit log are deliberately separate files and formats.
- **Retrieval-quality evaluation** (`python -m tools.evals`, contract in
  `context/retrieval-evals.md`): a separate, explicit measurement, not derived from
  the diagnostics or audit logs. Cases are validated strictly before anything runs;
  `run` checks freshness once before and once after the whole batch and refuses a
  stale index, or a claim-correction change during the batch, without writing
  anything; the scorecard is body-free and 0600 under the ignored
  `tools/evals/.local/runs/`; `compare` exits 1 on a regression and 2 on a malformed
  scorecard. Nothing reads a scorecard to change selection, ranking or
  qualification. Evidence: `tests/test_evals.py`
  (`test_refuses_malformed_cases`,
  `test_generation_is_deterministic_and_keeps_authored_cases`,
  `test_scorecard_is_body_free_and_private`,
  `test_stale_index_is_refused_without_a_scorecard`,
  `test_freshness_is_checked_once_before_and_once_after_the_batch`,
  `test_a_correction_recorded_during_the_run_is_refused`,
  `test_malformed_scorecards_are_refused`,
  `test_regressions_and_metric_drops_exit_nonzero`).
- **The MCP adapter reads qualified context and writes only when opted in.** By default it exposes
  sixteen read-only tools (`status`, `search`, `find_conflicts`, `check_answer`, `get`, `get_many`, `outline`, `catalog`, `review_events`, `omission`,
  `learnings`, `contradictions`, `match_cards`, `silver_context`, `silver_work_items`, `silver_graph`); `tests/test_mcp.py` asserts the set in `tests/support.py` and that `record_learning` and
  `propose_correction` are refused. `--learning-writes --agent-label` adds `record_learning`, which appends
  to the agent-learning store only (`tests/test_learnings_mcp.py`), and `--correction-writes --agent-label`
  adds `propose_correction`, which appends to the agent-contradiction store only
  (`tests/test_contradictions_mcp.py`); there is no tool that edits the corpus, catalog,
  review events or corrections, and a new write tool would be a change to these tests and a design discussion.
- **`catalog` and `review_events` stay inside the published selection (Kata azg7).** By default
  the adapter runs `context_index catalog --selected` and `context_index review-events`, which load
  the manifest, refuse a stale index (checked before and after the read) and pass the receipt IDs of
  `renditions[]` as `within_receipts`. `catalog_store.read_records` / `summarize_records` then build
  `catalog_current` from the same scope `read_records(receipt=...)` reads (receipt, sources, artifacts
  and relationships touching them), so `total_matching`, `next_after` and summary counts exclude every
  other record; `event_reader.Snapshot.query` filters events by `source.receipt_id` the same way. A
  scoped `state` carries only `state_token` and `scope`. `documents[]` entries have no receipt and are
  not listed. `--expose-catalog` (default off) runs the unscoped readers; `status` reports
  `expose_catalog` and each audit record carries it. The adapter wraps model-written event text in
  `{untrusted_text: ...}` and adds `untrusted_text_notice`; stored events are byte-identical.
  Evidence: `tests/test_mcp_selection_boundary.py`.
- **`omission` answers why one inbox path or receipt is not indexed (Kata e3ja).**
  Before it, every miss looked the same (`Search path is not in the selection`,
  `Locator not indexed`) and the reasons lived only in the intake ledger. Intake now writes one
  body-free `omissions` row per `(system, path)` to the ledger (`tools/intake/omissions.py`;
  additive, created by the next ledger writer; no content, hash or size): `ingest` records
  refusals, `excluded`, `failed`, `changed-since-intake` and `not-processed`; `qualify` records
  `pending-review`, `rejected`, `deferred` and `exception`; `deselect --apply` records
  `deselected`. A healthy path loses its row; a path a later whole-inbox run no longer finds keeps
  it with `seen=0`. The table observes the inbox rather than the saved requests, so it is not part
  of `docs`' recompute: `cohort audit-omissions` recomputes the refusal and exclusion rows and
  `cohort omissions-status` counts them. The MCP `omission` tool opens the ledger `mode=ro`,
  requires exactly one of `path` or `receipt`, refuses a stale index and answers `indexed`,
  `not-indexed` or `unknown` (nothing recorded the path, which is not `not-indexed`). Scope
  follows `#azg7`: by default no system label, receipt ID, ledger state or `duplicate-of` target
  outside the published selection is returned; `--expose-catalog` adds them. Response shape:
  [tools/context-mcp/README.md](../../../tools/context-mcp/README.md#why-is-a-path-not-indexed-omission).
  Evidence: `tests/test_omission_lookup.py` and `tests/test_omission_visibility.py`.
- **Agent findings** persist through the contribution/disposition contract
  (`agents/contributions.md`), which ends in a review, not through a trace store.
  No trace endpoint exists. The reasoning (an agent's own unsourced recollection
  retrieved next to sourced material is hard for a model to distinguish, and
  compounds) is an argument, not a measurement; if a recorded case shows repeated
  work the contribution route could not capture, revisit it. The learnings store above is not a trace
  store: it holds deliberate, attributed notes that stay low confidence, are kept out of `search` and
  `get`, and are disposed of by an operator.
