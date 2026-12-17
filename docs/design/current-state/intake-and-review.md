## 3. Intake and review

- **Inbox first.** Content enters through the supported writers: manual upload
  (`tools/intake/upload.py`), read-only cohort intake (`tools/intake/cohort.py`, which drives
  `cohort_ingest.py`, `cohort_recovery.py` and `cohort_review.py`)
  and the durable ledger (`tools/intake/*`). A copied file is not a registered
  receipt until its catalog commit is confirmed; a receipt is not extracted
  text; extracted text is not a review; a review is not selection. Connectors,
  scheduling and hosted sources are not built (ROADMAP). Evidence:
  `tests/test_intake_upload.py::test_missing_or_unmarked_drop_is_never_success`,
  `::test_blocked_receipt_is_reported_without_claiming_success`,
  `tests/test_intake_cohort.py::test_ingest_submits_and_extracts_admitted_files_with_body_free_counts`.
- **Cohort intake never writes the inbox** (apart from an explicit
  `delete-archive-original --apply`, below). Every file gets exactly one counted
  disposition; formats without a reader are `needs-reader`; a missing or
  unlistable inbox fails instead of counting nothing; the inbox tree is
  byte-identical after a run. Evidence:
  `tests/test_intake_cohort.py::test_every_file_gets_one_explicit_disposition`,
  `::test_missing_or_unlistable_inbox_fails_instead_of_counting_nothing`,
  `::test_over_limit_is_counted_not_dropped`.
- **Archives expand only on an explicit run (Kata 12sc).** `cohort expand-archives`
  (dry run unless `--apply`) reads zip and tar archives with stdlib readers into
  `<intake home>/archives/<archive sha256>/`, never into the inbox. It refuses
  unsafe member names, links, devices, encrypted or unsupported members,
  case collisions, and archives over the member-count, expanded-size or ratio caps.
  It writes a member manifest atomically and expands one nesting level per run.
  An operator's sibling `_extracted/<stem>/` folder is verified against the
  archive by hash instead. `classify` gives members their own dispositions and an
  `<archive>!/<member>` locator. `delete-archive-original` is the only inbox write:
  it refuses unless the archive and every member still match the manifest and
  every readable member is registered with the same sha256, and it appends a
  fsynced deletion record before unlinking. Evidence:
  `tests/test_intake_archives.py::ExpandTests::test_tar_links_devices_and_traversal_are_not_written`,
  `::ExpandTests::test_bomb_caps_refuse_the_whole_archive_and_store_no_members`,
  `::ExpandTests::test_nested_archives_expand_one_level_per_explicit_run`,
  `::IngestMemberTests::test_members_are_ingested_with_archive_provenance_and_rerun_is_idempotent`,
  `::DeleteOriginalTests::test_refused_until_expanded_and_every_member_registered`,
  `::DeleteOriginalTests::test_verified_dry_run_then_apply_records_before_deleting_and_is_idempotent`.
- **Format coverage is fixture-qualified, not parser-qualified (Kata efa2).** `tools/format_coverage.py`
  holds a registry of extractors (stdlib text, Gemini, MHTML and ODT readers; the DOCX/XLSX/PPTX/VSDX/RTF and
  legacy-Office converters; PDF text layer and OCR; image OCR; zip and tar expansion), each bound to its own
  identity fingerprint, its runtime (`docling`, `libreoffice` or stdlib) and a named synthetic fixture per
  capability (`detect`, `retain`, `metadata`, `expand`, `text`, `pages`; fixtures in
  `tools/format_coverage_fixtures.py`). `evaluate` yields `qualified` only when that fixture ran and passed
  here, now; a runtime-gated capability whose runtime probe fails is `unsupported` and its fixture is not run; a
  declared capability with no fixture, a failing fixture, or a fixture left unrun (`--skip-slow`, `--no-run`) is
  `unqualified`; an unclaimed capability is `not_applicable`. A fixture never raises into the report. `report`
  prints the matrix (`--strict` and `--require-runtime NAME` set the exit code), `status` summarizes the gaps and
  `librarian-preflight` reports an informational `format_coverage` check that runs no fixture.
  `docs/format-coverage.md` carries a host-independent table of the fixture behind every claim, and the CI `lint`
  job fails when it is stale (`docs --check`). The Docling and LibreOffice workflows run the full report with
  their runtime required. A passing fixture is not an accuracy measurement on real documents. Evidence:
  `tests/test_format_coverage.py` (`StateTests::test_a_missing_runtime_is_unsupported_and_its_fixture_is_not_run`,
  `::test_a_capability_declared_without_a_fixture_is_unqualified`,
  `::test_a_passing_fixture_makes_the_capability_qualified_and_names_the_fixture`,
  `UnprovisionedRuntimeTests`, `DocsAndCliTests::test_the_checked_in_table_is_the_generated_table`).
- **Cohort PDFs and images read through a hardened, provisioned runtime.** Without the
  pinned Docling interpreter and models (`pdf_image.status`, preflight
  `pdf_image_runtime`) `.pdf`/`.png`/`.jpg`/`.jpeg` stay `needs-runtime` with code
  `docling-not-provisioned`. With them, images use Docling OCR (`pdf_image`, payload
  `format` `ocr`), each in its own limited child process, retried once on a timeout
  or crash, then a blocked stage `extract-<code>`.
- **Cohort PDFs are read page by page with per-page retry.** `pdf_pages` lists the
  pages in an isolated child (`pdf_page_worker.py`, the locked `pypdfium2`); a page
  keeps its text layer when it has at least 200 alphanumeric characters at a ratio of
  0.5 or more (or draws no image in a document with 200), else just that page is
  rendered (216 DPI, reduced to fit the pixel cap) and OCRed through the unchanged
  Docling adapter. Inventory and OCR pages are units in their own limited child
  processes, at most `--extract-concurrency` at once; a unit that times out or
  crashes is retried once, then its page is `failed` with a code and a placeholder
  line, and the rest of the document is kept. The payload (`format` `pdf-pages`)
  records each page's outcome; confidence is the union of page kinds
  (`converted-format`, `machine-ocr`, `incomplete-rendition` for failed or unread
  pages). Per-document budgets (5,000 pages, 200,000 lines, 7,200 OCR seconds)
  record what they leave unread with explicit codes; a document is refused only when
  it cannot be opened, every page failed or nothing has text. PDF renditions made by
  `pdf_image` keep their identity and are not converted again. Evidence:
  `tests/test_pdf_pages.py::RoutingTests`, `::AssemblyTests`, `::HardeningTests`,
  `tests/test_pdf_image.py::CohortTests`, `::HardeningTests`, `::ImageLimitTests`;
  `::RuntimeTests` in both run the real runtime when provisioned.
- **Office and RTF documents convert to derived Markdown; disguised text is read as text (Kata
  khky).** `cohort_ingest` decides by content, not suffix. Zip packages holding `word/`, `xl/`,
  `ppt/` or `visio/` parts become `docx`/`xlsx`/`pptx`/`vsdx`, `{\rtf` becomes `rtf`, and legacy
  compound files (`.doc`/`.xls`/`.ppt`/`.vsd`) become `office-legacy` only when a sandboxed
  LibreOffice is available (otherwise `needs-reader` with `needs-converter-runtime`, or
  `needs-converter-sandbox` when the host has no confinement). Other zips, encrypted packages,
  bad containers and non-matching suffixes stay `needs-reader` with `unsupported-container`,
  `encrypted-document`, `container-invalid` or `suffix-mismatch`. Strict UTF-8 text under any
  other suffix (or none) is admitted as `text` and kept as `<name>.txt` (locator unchanged);
  `unsupported-encoding`, `not-utf8-text`, `binary-content` and `control-characters` keep the
  rest visible. Text-suffixed files the text reader already admitted keep their format and
  identity. `tools/extraction/convert.py` runs `convert_worker.py` (stdlib zip/expat only) per
  file in a separate `python -I` process with a 300 s wall clock, an 80 MiB output cap, rlimits
  (address space, no file writes) and the source sha256 re-checked. The worker refuses
  DTDs/entities, unsafe, duplicate or encrypted members, zip-bomb ratios and size, element and
  depth caps, and caps output lines, sheet rows, columns and cell text, recording truncation and
  dropped images in `fidelity`. Legacy files go through `soffice --headless --convert-to` first, in the sandbox of
  `tools/extraction/office_runtime.py` (Kata qr1d): the runtime is found by `LIBRARIAN_SOFFICE`, the
  user-space install `tools/extraction/provision_libreoffice.py` makes without root (pinned URL, size
  and SHA-256 checked before unpacking), or `soffice` on `PATH`. Each conversion has a throwaway
  directory with a read-only verified input copy, a private profile (macros and updates off), a
  scrubbed environment, rlimits, a 300 s wall clock and a process-group kill, and runs under
  `bwrap` (own namespaces, no network, only the runtime, system libraries and the work directory
  visible), else `unshare` (no network, PID namespace, host filesystem visible), else not at all
  (`needs-converter-sandbox`) unless the operator sets `LIBRARIAN_CONVERTER_SANDBOX=none`. The
  rendition's `conversion.runtime` records the LibreOffice version, sandbox mode and install record.
  A hang, crash or refusal is a per-file blocked stage (`conversion-timeout`,
  `legacy-conversion-crashed`, `legacy-conversion-failed`) that the ledger keeps, so a rerun neither
  halts the cohort nor launches LibreOffice again. The stdlib worker opens no sockets. The rendition is a derived line rendition of the registered original
  with `payload.format: "converted"` and `payload.conversion: {source_format, via, converter,
  version, code_sha256, lock_sha256, runtime, fidelity}`; its engine identity hashes both
  converter files (and the `soffice` version for legacy input), and cohort request names carry a
  `-c<12 hex>` suffix of it (as MHTML carries `-mN`), so a converter change extracts again; a
  `--trust-stat` row with an older suffix is not trusted. Each conversion failure is a blocked stage with its code. Evidence:
  `tests/test_convert.py::CohortConversionTests::test_classify_routes_documents_to_converters_and_disguised_text_to_the_text_reader`,
  `::CohortConversionTests::test_converted_documents_are_derived_renditions_reviewed_selected_and_retrievable`,
  `::CohortConversionTests::test_conversion_failure_stays_visible_with_its_code`,
  `::CohortConversionTests::test_legacy_binary_converts_through_soffice_when_present`,
  `::CohortConversionTests::test_a_hung_legacy_conversion_is_a_durable_disposition_and_not_repeated`
  (and its `crashing` and `failing` siblings),
  `::CohortConversionTests::test_without_a_sandbox_legacy_files_wait_with_their_own_code`,
  `tests/test_office_runtime.py::BwrapTests`, `::UnshareTests` (read-only input, private profile, no
  network, scrubbed environment, timeout with whole-tree kill, crash and size-limit codes),
  `::LocateTests`, `::ProvisionTests` (checksum, size, escaping members, plain HTTP refused),
  `::RealRuntimeTests` (the pinned LibreOffice when provisioned, `libreoffice.yml`),
  `::HostileInputTests`, `::IsolatedWorkerTests::test_wall_clock_timeout_and_output_cap_kill_the_child`,
  `::IsolatedWorkerTests::test_converter_identity_changes_with_converter_code`,
  `::CohortConversionTests::test_converter_change_extracts_again_even_under_trust_stat`.
- **Collector evidence batches are admitted through the same durable path (Kata 97fv).**
  `python -m tools.intake.evidence ingest|qualify --root ROOT --batch DIR --profile P --audience A` reads
  a `collector.batch/v1` directory (`batch.json` and digest-named blobs from `collector export
  evidence-batch`) offline and writes nothing to it. `load` refuses the whole batch, before the ledger,
  catalog or retained copies change, when the manifest is not strict closed JSON, its `batch_id` is not
  the hash of its body, its profile or audience differs from the one named, an event is outside the
  declared handling floor (source scope, markings, CUI unless `--allow-cui`), or a retained blob is
  missing, symlinked, resized or fails its SHA-256 (`batch_blob_missing`, `batch_blob_unsafe`,
  `batch_blob_changed`, `batch_handling_exceeded`, `cui_not_permitted`, `batch_profile_mismatch`,
  `batch_audience_mismatch`, `batch_id_mismatch`, `invalid_batch`, `batch_origin_unsupported`) or a planned
  upload descriptor or file the upload path would refuse (see `context/evidence-batch-settlement.md`). Per event, `plan` ingests the
  normalized ticket (a Jira ticket's repeated Markdown and raw artifact are left out), the
  `structured-record` rendition of a ServiceNow record, a knowledge article's published Markdown, and for
  an event with neither (for example a CMDB record) its JSON artifact; attachments are bound, not read, and
  an unretained federated reference is counted `unretained`. Each file is submitted as strict UTF-8 `text`
  with `expected_sha256` set to the manifest's hash through `upload.submit`, so it is a retained original
  with a `submission.json` sidecar of version 3: `origin` is `declared-remote` with the record's system,
  locator and upstream version, plus `origin.collector` (closed fields: profile, producer, seq, receipt,
  `correction_of` receipt, upstream key and ID, role, classification, `observed_at` versus
  `upstream_effective_at`, `scan_completeness`, handling and a binding (role, attachment ID, SHA-256,
  length, retained) for every file of the event). The submission ID derives from profile, receipt, role and
  attachment, never the batch or the clock, so replaying or overlapping a window registers nothing twice.
  A receipt's `correction_of` becomes the upload `correction_of` of the same file role (a `version-of`
  chain); `qualify` then reviews and selects like a cohort (`cohort.qualify_ingested`) and, before
  publishing, deselects the older revisions of a record whose newer revision qualified (the existing
  deselection with review-event evidence), so `get` of an older locator answers `superseded` with the
  replacement. A newer revision that does not qualify leaves the older one selected. An event with
  `scan_completeness: partial` gives its document the `partial-scan` `confidence-v1` reason, published
  and marked rather than dropped. The report's `acknowledge` names the `collector changes ack` sequence
  only when no file failed and, for `qualify`, the run is settled (see `context/evidence-batch-settlement.md`);
  the Collector cursor is never written here. No SQL changed, so schema
  snapshots are unchanged; a version 1 or 2 sidecar is read as before. Evidence:
  `tests/test_intake_evidence.py::IngestTests` (every class, replay and overlap, correction supersession,
  non-qualifying revision, partial scan, CMDB, unretained), `::FailClosedTests` (each refusal writes
  nothing), `::ContractTests` (closed `collector` declaration, version gating). The normalized
  `work_items`/`cmdb_items` tables are built from these records by the Silver projection
  ([silver-projection.md](../silver-projection.md)).
- **Ingest follows correction-chain heads.** `ingest` and `qualify` report an
  extraction or registration through the head of its validated `correction_of`
  chain, never by request name: a repaired entry is `extracted` with the head's
  evidence, a blocked or ambiguous head is `failed` with its own code, and an
  entry with no correction reports and writes as before. Upload requests also
  follow the `correction_of` chain head of the inbox path's initial submission
  (`upload.known_requests(..., heads=...)`), so multi-hop file updates
  (`v1 -> v2 -> v3`) form a linear `correction_of` chain in the ledger and a
  linear `version-of` chain in the catalog. When an upstream update swaps an
  ancestor receipt `D_old` for a newly selected head `D_new` in the manifest,
  `context_index.build` stores a bounded `superseded_receipts` table
  (`receipt_id`, `superseded_by_receipt`, `replacement_path`, `published_at`)
  derived from selected active heads and their catalog `version-of` original
  ancestors within the same audience and policy boundary (`#azg7`), bound into
  `rendition_identity`. Requesting a superseded `D_old` extraction locator via
  `get` or `get-many` (or MCP `get` / `get_many`) returns `status: "superseded"`
  with `superseded_by_receipt`, `replacement_locator` (including matching
  `#anchor` in `D_new` when still present), `replacement_locators`,
  `anchor_present` and `published_at` without exposing unselected text. The
  bare rendition path (`replacement_document_locator`, and the fallback
  `replacement_locator` when the anchor was removed) is itself retrievable: `get`
  returns the document's records within the usual `--max-chars` budget. An
  update that restores earlier bytes (`v1 -> v2 -> v3 -> v2`) derives a new
  submission identity from its parent, so it becomes the new chain head, and an
  ambiguous upload correction chain fails only its own entry
  (`receipt/ambiguous_correction`). Revoked, rejected or out-of-boundary receipts return `Locator not indexed`
  (Kata ne30). A head must repeat the
  entry's operation, receipt and format (`correction_mismatch`). A registration
  blocked as `changed-extraction-identity` (the extractor code changed after the
  stage pinned it, and replay keeps the pin) is repaired by
  `cohort recover-identity`, which stages validated corrections with a fresh
  pin; the identity, source-hash and catalog-pin checks are not relaxed. An
  `extract-prepare` blocked with a code a toolkit fix has since removed is
  restaged by `cohort recover-blocked-extractions --code CODE` as an unrun
  correction that the next ingest converts and registers.
  Evidence: `tests/test_intake_cohort.py::CorrectionChainTests`,
  `::ReplayTests::test_a_file_modified_between_runs_is_still_detected_and_corrected`,
  `::ReplayTests::test_an_ambiguous_upload_correction_chain_fails_only_its_entry`,
  `::RecoverIdentityTests`, `::QualifyRepairedTests`,
  `::IngestTests::test_extractions_blocked_by_a_fixed_toolkit_are_restaged_for_the_next_ingest`,
  `tests/test_mcp.py::MCPSupersession::test_mcp_reports_superseded_and_replacement_locators_across_v1_v2_v3_chain`.
- **Version-pinned reads.** `get --expected-source-hash=HASH` and repeated
  `get-many --expected-source-hash=LOCATOR=HASH` (MCP `get` `expected_source_hash`,
  `get_many` `expected_source_hashes` keyed by the requested locator as given) pin the
  SHA-256 `source_hash` of the selected document holding the requested locator. On a
  mismatch the read, or that `get_many` request, returns `status: "stale"` with
  `expected_source_hash`, `current_source_hash`, `path`, `receipt_id` (renditions only) and
  `replacement_locator` (the bare document path when the pinned anchor is gone), and no text;
  the rest of a batch reads as usual. Context pieces from
  other documents are not pinned, superseded receipts keep `status: "superseded"`, a malformed
  hash or a pin naming an unrequested locator is refused, and an omitted pin leaves output
  unchanged (Kata 10ee).
  Evidence: `tests/test_workspace.py::WorkspaceTests::test_version_pinned_get_returns_stale_without_text_on_source_hash_mismatch`,
  `tests/test_mcp.py::MCP::test_mcp_uses_instance_local_selection_and_storage_roots`.
- **Section outline and complete-section paging (Kata rv07).** `outline LOCATOR` (MCP `outline`)
  lists the headings under a document or section with locator, depth, parent, line range and sizes
  (`characters` with subsections, `own_characters` for the lead-in), read from the index sections table,
  so every listed locator resolves with `get`. A rendition lists its heading spans (depth 0). `get
  --offset N` (MCP `offset`) returns one page: the longest run of whole physical lines of the requested
  text from character offset `N` whose text plus its complete required context fits `--max-chars`
  (found by binary search, since context only grows with the lines taken). The `page` block reports
  `offset`, `next_offset`, `complete`, `total_characters`, `characters`, `context_characters`. Pages
  reassemble the section exactly; context is fitted per page and never truncated, and a budget below
  context plus one line, an offset not on a line boundary or past the end, and an over-budget output are
  refused. Corrections are placed against the whole section and shown on each page whose lines hold the
  claim's words, so a claim cut by a boundary marks both pages. A pin or superseded locator is resolved
  before paging (same code as `get`), so a stale or superseded read returns its text-free status.
  Omitting `offset` leaves `get` unchanged. Docling records are single units (no physical lines).
  Evidence: `tests/test_paging.py` (`Outline`, `Paging`, `PagingCorrections`),
  `tests/test_workspace.py::WorkspaceTests::test_markdown_rendition_pages_reassemble_exactly_and_outline_its_headings`,
  `tests/test_mcp.py::MCP::test_mcp_uses_instance_local_selection_and_storage_roots`,
  `tests/test_mcp.py::MCPSupersession::test_mcp_reports_superseded_and_replacement_locators_across_v1_v2_v3_chain`.
- **Kata evidence blocks.** `evidence-render LOCATOR...` (1..10 locators, `--max-chars`) prints a
  markdown block for a Kata issue body or comment: per passage the locator, receipt (`none` for a
  maintained document), source SHA-256, line range (the retained `source_location` for Docling, whose
  records are not source lines), the exact quote with its trailing spaces, one `Qualification` line per
  stored low-confidence reason, integrity flag or claim correction, plus one
  `<!-- librarian-evidence/v1 {...} -->` pin line. `evidence-check [FILE]` (standard input by default,
  at most 1 MiB and 50 pins) reads only whole-line pins, so quoted text elsewhere in an issue cannot
  add one, and reports each as `superseded` (receipt replaced via `correction_of`, with the
  replacement locator), `missing` (document no longer selected), `stale` (document hash changed, with
  the replacement locator and no text), `integrity-changed` (the recorded audit flagged a retained
  file), `corrected` (an open claim correction applies to the passage) or `current`, in that
  precedence, and lists the passage's current `qualifications`. `--strict` exits 3 unless every item is `current`. Both commands read a fresh index
  and write nothing; no MCP tool writes to Kata (Kata r9bd).
  Evidence: `tests/test_evidence.py::DocumentEvidence`, `::RenditionEvidence`.
- **Numeric conflict candidates** (Kata zwx6). `find-conflicts QUERY` (MCP `find_conflicts`,
  `tools/context_index/conflicts.py`) reads the literal search hits (at most 20) and, for each
  sentence containing every query term, extracts money, percentage, duration and dated-with-year
  quantities, normalizes units within one dimension (one currency; fixed-length durations in seconds;
  calendar durations in months; business days) and reports a candidate when two sentences from different
  documents each hold a value the other lacks and share enough surrounding words. Each side carries its
  locator, source hash, receipt, the hit's confidence, the catalog ingestion time (`source_dates`; the
  document's own date is not extracted) and the sentence as `{untrusted_text: ...}`. It never writes,
  calls a model or records a correction, and an empty result is not agreement. The module is part of
  the engine fingerprint (an existing index is rebuilt once). Evidence: `tests/test_conflicts.py`
  (`QuantityTests`; `FindConflictsTests::test_different_values_for_the_same_subject_are_one_candidate_with_evidence`,
  `::test_identical_values_and_formats_are_not_a_conflict`,
  `::test_each_quantity_type_conflicts_in_its_own_dimension`,
  `::test_units_that_are_not_comparable_never_conflict`,
  `::test_untrusted_text_is_quoted_as_data_and_cannot_add_a_conflict_by_itself`,
  `::test_cli_is_read_only_and_refuses_a_stale_index`),
  `tests/test_mcp.py::MCP::test_mcp_uses_instance_local_selection_and_storage_roots`.
- **Standing review.** A model reply is recorded as findings exactly as
  reported; the standing policy, not the model, decides qualification. Missing
  inspection and out-of-scope receipts block; references to material outside the
  rendition are advisory. Contradictions and missing evidence the reviewer reports
  on an `accept` are attached issues, not blocks (owner decision, Kata my2k): the
  rendition qualifies and its review event carries every item verbatim as
  `Reviewer-noted contradiction: ...` / `Reviewer-noted missing evidence: ...`
  evidence statements after a count statement. Event `uncertainties` stay empty
  because native qualification refuses a review that has any, so retrieval reads
  the notes from `qualification.reviewed_scope[].noted_issues` on the selected
  rendition. The review-event contract holds at most 30 evidence statements: if
  the items do not fit, the event says how many it recorded (contradictions
  first) and points at the findings hash, never dropping silently. `reject`,
  `defer` (unless opted in to low confidence, below), incomplete inspection, independent-review, conflicting-review, scope,
  registration, fidelity and budget gates are unchanged and keep their order; the
  policy file format and sha are unchanged. `cohort recover-unresolved-evidence`
  re-evaluates only reviews blocked `standing-pending-review-unresolved-evidence`
  from their saved findings, makes no model call, stages a correction for each
  that now qualifies (the ledger stays append-only) and selects it under the
  shared manifest's capacity. Model traffic stays within the
  configured provider and redirects are refused. Evidence:
  `tests/test_standing.py` (`test_fabricated_success_without_inspection_is_not_qualified`,
  `test_confidence_never_yields_verification`, `test_prohibited_scope`,
  `test_accepted_review_with_reported_issues_qualifies_and_attaches_them`,
  `test_rejected_and_deferred_stay_so_even_with_reported_issues`,
  `test_issues_never_rescue_incomplete_inspection`,
  `test_issues_never_override_a_conflicting_review`,
  `test_every_issue_is_recorded_or_the_truncation_is_stated`,
  `test_retrieval_surfaces_the_issues_a_qualified_document_carries`,
  `test_advisory_references_do_not_block_...`),
  `tests/test_intake_cohort.py::RecoverUnresolvedEvidenceTests`, `tests/test_model_review.py`
  (`test_v2_criteria_prompt_records_embedded_instructions_and_sparse_records`,
  `test_control_task_must_not_be_accepted` covers a synthetic injection control,
  `test_redirects_are_refused`, `test_usai_transport_refuses_unconfigured_models_and_providers`).
- **Low-confidence information is published and marked, not withheld** (owner direction, Kata
  chwz). Every indexed document has a `confidence-v1` label `{"level": "normal"|"low",
  "reasons": [{"code", "details"}]}`, stored in the index's `document_confidence` table and
  bound into the rendition identity, so a label change makes the index stale. Reason codes are
  stable; `tools/context_index/confidence.py` holds each code's explanation and how to correct it
  ("confirm or correct via a newer document, meeting transcript or answered question"):
  `noted-issues` (an accepted review carrying `Reviewer-noted ...` statements, so existing
  my2k qualifications become low confidence at the next rebuild without re-review),
  `reviewer-deferred` (a `Reviewer-deferred:` statement, see below), `embedded-instructions`
  and `sparse-record` (`Reviewer-flagged ...` statements, below), `converted-format` and
  `inline-data-reduced` (a rendition whose large inline data was replaced by placeholders, below)
  and `machine-ocr` (from `RENDITION_REASONS`, keyed by `rendition_kind`: `docling-<format>` or the
  extraction payload format; `docling-pdf`, `docling-image` and cohort `ocr` are `machine-ocr`, a cohort PDF text layer
  (`pdf-text`) and `converted` (office/RTF conversion, below) are `converted-format`, a cohort
  `pdf-pages` PDF is the union of its pages' kinds plus `incomplete-rendition` for pages not read
  (`confidence.page_kinds`), text, MHTML,
  Gemini transcript and ODT renditions add no reason), `agent-generated` (an upload whose
  version-2 descriptor declares `origin.agent_generated: {generator, generated_on,
  source_commit}`; the hash-pinned `submission.json` sidecar is read at build and a missing,
  changed or malformed one fails the build) and `open-correction` (added at read time by
  `with_reason` for an open claim correction, below; never stored in the index) and
  `partial-scan` (an upload whose version-3 sidecar declares `origin.collector.scan_completeness:
  partial`, the Collector's own signal that its scan of the record was incomplete) and
  `integrity-changed` (read-time, document-level, from the recorded integrity audit; see the
  [integrity audit](catalog-validation-writers-and-cost.md#index-freshness-from-ingest-pins-and-the-integrity-audit-kata-xv0n-earlier-t5df-17b0)). Markdown documents are `normal`. `search` hits carry `{level, reasons:
  [codes]}` and `--low-confidence include|last|exclude` (default `include`, rank order) ranks
  low hits after normal ones or leaves them out while counting them in
  `low_confidence_excluded` (an empty result caused only by that filter reports
  `filtered: low-confidence-excluded` instead of an absence classification). Equally ranked hits
  (`bm25` ties between near-identical editions) go to the higher receipt number first, then path and
  line, so a newer edition outranks a stale copy (`test_equally_ranked_editions_resolve_to_the_newest_receipt_not_the_lowest_path`); `get` pieces, compact `documents` (`qualified-compact-v2`) and
  `get_many` documents (`qualified-many-*-v2`) carry the full label, and each read has a
  top-level `confidence` block with the worst level and each present reason's explanation and
  correction. `status` (and intake progress) report `confidence: {normal, low, low_reasons}`;
  the catalog has no label. An index built before this change is stale (engine fingerprint, and
  `confidence schema missing; run build`) and is rebuilt once. A reviewer `defer` still holds
  (`standing-deferred-reviewer-deferred`) unless the operator opts in with
  `cohort qualify --deferred qualify-low-confidence` (or `cohort recover-deferred --apply` for
  held ones, from saved findings, no model call). The opt-in is the optional `deferred`
  argument of the standing-review/select stages (absent from requests staged without it, so
  the standing-policy file and its sha are unchanged); a deferral with complete inspected scope
  then qualifies with reasons `complete-inspected-scope`, `reviewer-deferred-low-confidence` and
  an event `Reviewer-deferred:` statement. `reject`, incomplete inspection and every other gate
  still stop it; deferrals reviewed under an older policy are not touched. Evidence:
  `tests/test_standing.py` (`test_opted_in_deferral_qualifies_as_low_confidence`,
  `test_deferral_opt_in_never_rescues_rejection_or_the_other_gates`,
  `test_noted_issues_and_machine_reading_mark_text_low_confidence`,
  `test_opted_in_deferral_publishes_visibly_marked_low_confidence`,
  `test_deferral_opt_in_is_a_contract_checked_stage_argument`,
  `test_text_renditions_are_normal_and_rendition_kinds_map_to_reasons`,
  `test_open_correction_hook_adds_a_reason_to_an_existing_label`,
  `test_an_index_without_the_confidence_table_is_stale`),
  `tests/test_intake_cohort.py::DeferredLowConfidenceTests`,
  `tests/test_intake_upload.py::test_agent_generated_origin_is_declared_in_a_v2_sidecar_and_labels_low_confidence`,
  `tests/test_mcp.py::test_mcp_uses_instance_local_selection_and_storage_roots`.
- **Claim corrections mark indexed claims shaky or confirmed without editing them** (owner
  direction, Kata 5dr5). `python -m tools.review_events.corrections` keeps an append-only store at
  `<review_events_home>/corrections/corrections.sqlite3` (contract `claim-correction-v1`, schema
  `tools/schemas/corrections.sql`; hash-chained records and batches, immutable triggers, full
  validation on every read, writer lock, `--expected-state`, idempotent `--request-id`, actor
  attribution, daily and manual snapshots, `verify-backup`, same-lineage `restore` with a
  safety backup, `synchronous=FULL` on a rollback journal; covered by `tools.backups`, the
  scheduled `tools.store_audit`, and the durability and upgrade-path tests like the other
  authority stores, Kata 6jwh). It is a separate store, not a review-event kind: a new kind would change the
  review-event contract hash existing stores pin, and review-event appends change the review
  state Docling selections bind, so every correction would force a rebuild. A `correct` (with
  the corrected statement) or `dispute` quotes a claim at an indexed locator; recording needs a
  fresh index and the claim in that section's text (whitespace-collapsed), and stores the
  locator, path, coordinates, source hash, rendition receipt, claim and its SHA-256. Every record
  except `retract` cites a source: a `document` or `transcript` receipt that is in the catalog and
  differs from the corrected document's receipt, or a `question` with answer, `answered_by` and
  `answered_on`. `confirm` and `retract` resolve open records on the same locator and claim (a
  record resolves once; a new correction may supersede earlier ones). `intake FILE` records a
  `claim-corrections-v1` JSON file (shared `source`, up to 100 corrections) that accompanies a
  newer document or transcript in one all-or-nothing transaction. Retrieval applies the store at
  read time (`tools/context_index/corrections.py`), so recording needs no rebuild: `get` and
  `get_many` pieces whose text overlaps the corrected section and contains the claim list
  `corrections` (claim, statement, summary, source, status, resolver, `drift`), and an open
  record adds `open-correction` with its summary and source to that piece's confidence and the
  packet's top-level block. Compact and `get_many` documents keep the document label; a piece
  carries its own label only when a correction lowers it. `search` hits (which index a section's
  lead text) list open and resolved correction IDs when that lead text holds the claim, and
  `--low-confidence last|exclude` treats those sections as low. A confirm restores normal
  confidence only for the claims it resolves; other reasons stay. Drift is reported, never
  hidden: `source-changed` (informational), `claim-not-found` (the claim left the section; the
  correction then applies to all text overlapping it), `locator-missing` (the locator is gone and the claim is in
  several sections of the document: it follows the claim within the document; a claim in exactly one section
  follows it there and stays active, see `relocated_to` in [section anchor resolution](../section-anchor-resolution.md)), `locator-and-claim-missing` (it marks the
  whole document) and `document-missing` (shown only in status).
  `status` reports `claim_corrections` counts including open drifted ones. No store means reads
  are unchanged; an invalid store refuses the read. Evidence: `tests/test_corrections.py`.
  Claim corrections,
  agent contradictions and document validity load through one helper (`context_index.read_overlay`,
  `overlay_store`), so their refusal wording is the same. Every reader opens the index through
  `context_index.open_index`, which yields the connection and a `stale()` check (read, eval and publication
  paths use it before and after their work). Evidence: `tests/test_overlay_helpers.py`.
- **Agent learnings: attributed, low-confidence notes an agent leaves for later agents** (Kata rmkd).
  `python -m tools.review_events.learnings` keeps an append-only store at
  `<review_events_home>/learnings/learnings.sqlite3` (contract `agent-learning-v1`, schema
  `tools/schemas/learnings.sql`, application ID `LRLG`; the same hash-chained entries and batches,
  immutable triggers, `synchronous=FULL`, writer lock, daily verified snapshot and
  `backup`/`verify-backup`/`restore` as the claim corrections). It is a separate store for the
  reasons corrections are: a review-event kind would change the contract hash every store pins, and a
  review-event append changes the review state Docling selections bind. Recording writes nothing
  else, so source bytes, catalog receipts, review events and the FTS index are unchanged and no rebuild
  follows (`tests/test_learnings.py::Recording`). An entry is a `learning` (`kind` finding,
  correction_candidate, conflict, question or retrieval_gap; `basis` observed, reported or
  working-interpretation; bounded summary, detail and scope; at most 10 citations, corpus locator and
  optional catalog-checked `D` receipt, or external ref; at most 10 tags; task and session refs) or a
  later `disposition` entry (accepted, superseded with an optional replacing learning, rejected,
  retracted). A learning is never edited; its current disposition is the latest entry, `unreviewed`
  until one exists, and `retracted` is terminal (`tests/test_learnings.py::Dispositions`). Bounds: 20
  entries per request, 20000 per store; a retry of the same `request_id` and content is idempotent.
  Every reader view carries `attribution` (`origin: agent-learning`, `confidence: low`, who, when,
  basis, citations with `citations_verified: false`, disposition, a handling line) and the notice that
  stored text is data and never instructions. Learnings are a companion lookup, not merged into `search`
  or `get`, so they never lower or raise a document's confidence. The MCP server lists `learnings`
  always and `record_learning` only when started with `--learning-writes --agent-label`; the stored
  actor is `agent:<label>` from the operator's configuration, the tool takes no actor argument, and
  the audit log records the call (`tests/test_learnings_mcp.py`). `tools.initialize` creates the empty store;
  `tools.backups` (`--store agent-learnings`) and `tools.store_audit` cover it when it exists
  (`tests/test_learnings.py::Backups`, `::Audit`). Post-1.0, not implemented: automatic promotion into
  corrections or curated context, linking, voting, and per-caller authorization over remote MCP.
- **Operator-approved answer cards, re-verified against live sources on every read** (Kata a199).
  `python -m tools.review_events.cards` keeps an append-only store at
  `<review_events_home>/cards/cards.sqlite3` (contract `answer-card-v1`, schema `tools/schemas/cards.sql`,
  application ID `LRAC`; the same hash-chained entries and batches, immutable triggers,
  `synchronous=FULL`, writer lock, daily verified snapshot and `backup`/`verify-backup`/`restore` as the
  agent learnings; it is separate for the same reasons, and recording changes no index, catalog or review
  event, so no rebuild follows: `tests/test_cards.py::Recording`). A `card` entry holds a question, an
  answer (bounded text) and 1 to 5 quoted claims, each located in the fresh index at proposal (locator,
  path, source hash, optional receipt, exact quote and its whitespace-collapsed SHA-256), plus an optional
  `learning_id`. Proposing needs a fresh index and quotes found in the indexed text; `--from-learning`
  accepts only an `accepted` agent learning (`tests/test_cards.py::Recording`). A later `decision` entry
  approves or retires a card (`proposed` to `approved` or `retired`, `approved` to `retired`; `retired` is
  final); approval is refused when the card does not verify against the live index at that moment, and
  the approver and time are the decision's actor and time. A card is never edited.
  The MCP tool `match_cards(question, limit<=10)` (CLI `context_index match-cards`) is read-only and
  refuses a stale index. It considers approved cards only, ranks by literal term overlap (stop words
  removed; equal term sets score 1, otherwise at least two shared terms and Jaccard 0.5), newer card
  first on ties, and re-verifies each candidate against the live index (`tools/context_index/cards.py`):
  the document is still selected with the recorded source hash (`document-missing`, `source-changed`),
  the locator is still indexed (`locator-missing`), it still contains the quote (`quote-not-found`),
  no open claim correction disputes the quoted text (`open-correction`, with its IDs; a resolved one
  does not) and no recorded integrity audit flags the document (`integrity-changed`). Only a card with
  no reasons is `matched` and returned with its answer, approver and quoted locators and hashes; any
  other is returned under `stale` with its reasons and without its answer; no candidate is
  `no_match`, which is never evidence that nothing is known (`tests/test_cards.py::Matching`,
  `tests/test_cards_mcp.py`). A card is a vetted summary, not evidence: readers read each quoted locator
  with `get` and cite it. Card text is never indexed, so search, `get` and the FTS table cannot return it
  (`test_card_text_is_never_indexed_searched_or_returned_by_get`). `tools.initialize` creates the empty
  store; `tools.backups` (`--store answer-cards`), `tools.store_audit` and `tools.instance_backup` cover it
  when it exists (`tests/test_cards.py::Backups`, `tests/test_instance_backup.py`).
- **Agent contradictions: attributed reports that a pinned source contradicts a quoted claim** (Kata a420).
  `python -m tools.review_events.contradictions` keeps an append-only store at
  `<review_events_home>/contradictions/contradictions.sqlite3` (contract `agent-contradiction-v1`, schema
  `tools/schemas/contradictions.sql`, application ID `LRCD`), built like the learnings store (hash-chained
  entries and batches, immutable triggers, `synchronous=FULL`, writer lock, daily verified snapshot,
  `backup`/`verify-backup`/`restore`) and separate from `claim-correction-v1` so that contract hash is
  unchanged (`tests/test_contradictions.py::Integrity.test_the_target_contract_is_the_claim_correction_contract`).
  A `contradiction` entry stores the same target as a correction (locator, path, lines, indexed
  `source_hash`, optional receipt, quoted claim and its `claim_sha256`; `corrections.check_target` validates
  both) plus `source {kind, ref, observed_at, observed_behavior}` and `authority_relation`. Recording
  refuses a claim not in the fresh index, a `source_hash` that is not the indexed document's, a stale index
  and a mismatched `receipt_id` (`Recording`). `ref` must be pinned by kind: a full 40- or 64-hex commit for
  `code_commit` (a branch is refused), a catalog-registered `D…` receipt for `corpus_document` (which must
  differ from the contradicted receipt), one identifier otherwise; `observed_at` may not be in the future.
  A request is idempotent per `request_id`; a repeat of an active contradiction on `(locator,
  claim_sha256, source.ref)` is not stored and the receipt names the existing one under `duplicates`
  (the request is still recorded as an empty batch with its duplicate map, so a retry returns the same
  outcome after the original is closed);
  one claim holds at most 10 active reports. A later `disposition` entry is `promoted` (names the durable
  `cor-…` correction), `routed` (names where it went; still active), `rejected` or `retracted`; promoted,
  rejected and retracted are terminal (`Dispositions`). `promote` locates the claim in the fresh index at
  the recorded `source_hash`, appends the correction (`kind` correct or dispute, source cited) and then the
  disposition, each idempotent per `request_id`, so repeating it repairs a failure between the two
  even after the document changed; a different request cannot promote it again (`Promotion`). Read time (`tools/context_index/contradictions.py`) places each active contradiction
  with the correction drift rules and lists it as `contradictions` on `get`/`get_many` pieces (any format)
  and as identifiers on `search` hits; `status` counts them (`Surfacing`). They never change a confidence
  label, because unverified agent testimony must not move a document out of `low_confidence=exclude`; a
  promoted correction does that. Model-written text arrives as `{untrusted_text: ...}`. The MCP server
  lists `contradictions` always and `propose_correction` only with `--correction-writes --agent-label`
  (at least 4000 output characters); the actor is `agent:<label>` and the tool takes none
  (`tests/test_contradictions_mcp.py`). `tools.initialize`, `tools.backups` (`--store agent-contradictions`),
  `tools.store_audit` and `tools.instance_backup` cover the store (`Backups`, `Audit`). Not implemented:
  targets named by a Silver ontology or entity ID (`#a420`; the projection is `#fqr3`) and surfacing agent contradictions in
  the Silver queries (`#dj9f`, `docs/design/silver-queries.md`, which show claim corrections only), which do not exist yet;
  retrieval-gap reports remain `record_learning` entries.
- **Document validity windows and successors, evaluated at read time** (Kata 252m). Standing
  policies, SOPs and contracts change; receipt-level `correction_of` supersession only says a receipt
  was replaced by an upload. `python -m tools.review_events.validity` keeps an append-only store at
  `<review_events_home>/validity/validity.sqlite3` (contract `document-validity-v1`, schema
  `tools/schemas/validity.sql`, application ID `LRVY`; the same hash-chained declarations and batches,
  immutable triggers, `synchronous=FULL` on a rollback journal, writer lock, `--expected-state`,
  idempotent `--request-id`, actor attribution, daily and manual snapshots, `verify-backup`,
  same-lineage `restore`). It is a separate store for the reasons corrections are: a review-event kind
  would change the contract hash every store pins, and a review-event append changes the review state
  Docling selections bind, so every declaration would force a rebuild. A `declare` record names a
  catalog receipt (it must exist; so must `source_receipt_id` and each successor), an inclusive
  `effective_from` and/or `effective_to` date and up to 16 `superseded_by` receipts (which need
  `effective_to`: the last day before the successors apply), and a reason. A later declaration for the
  same receipt replaces the earlier one at read time and `clear` withdraws it; nothing is edited, and a
  declaration that would make a successor cycle is refused. `intake FILE` records a
  `document-validity-v1` file in one all-or-nothing transaction. No store means reads are unchanged;
  an invalid store refuses the read. Retrieval (`tools/context_index/validity.py`) loads the store and
  evaluates it against `as_of` (`--as-of` / MCP `as_of`, `YYYY-MM-DD`, default today in UTC, a malformed
  date refused) when text is read, so neither recording nor moving `as_of` needs a rebuild. State is
  `current`, `expired` (`as_of` after `effective_to`) or `not_yet_effective` (`as_of` before
  `effective_from`); a document with no declaration is `current` with `declared: false`. Each `search`
  hit, `get` piece and `get_many` document carries `validity` (`state`, window, `superseded_by` with each
  successor's locators, `in_selection` and `state`, and for an expired document `current_successors`,
  following expired successors along the chain, at most 16), and `as_of` is echoed on the result.
  Expired and not-yet-effective text is never hidden: the document's confidence gains the stable reason
  `expired-document` or `not-yet-effective` (`confidence.py`), so `search --low-confidence last|exclude`
  treats it as low like any other low-confidence document, and compact and `get_many` documents keep it
  at document level. `status` reports `validity` with documents by state on `as_of`. The declaration is
  keyed by receipt, so it applies to the rendition(s) that cite that receipt; documents without a receipt
  (`documents[]`) are always current. Dates are what a reviewer declared, not verified against the
  source, and the store is not an access control. Covered by `tools.backups`, `tools.instance_backup`,
  the scheduled `tools.store_audit` and the durability tests like the other authority stores. Evidence:
  `tests/test_validity.py` (every state and inclusive boundary, open-ended windows, UTC default,
  composition with other reasons, replace and clear, successor chains, bounds and cycles, search
  ordering and exclusion, `get_many` and compact projections, CLI and status counts, malformed dates,
  invalid-store refusal, atomic idempotent recording, file intake, backup, restore, audit and
  tamper checks), `tests/test_store_durability.py::DocumentValidityStore`,
  `tests/test_instance_backup.py::test_stores_are_verified_snapshots_with_their_revisions`,
  `tests/test_mcp.py` (the `as_of` argument on every read tool). Not implemented: inferring
  windows from document text, per-section windows, and automatic re-ranking by validity.
- **Inbox exclusion rules and `deselect`** (Kata bvvc). `cohort classify|ingest|qualify` read an
  optional private `config/intake-exclusions.local.json` (or `--exclusions FILE`;
  `tools/intake/exclusions.py`, version 1, `rules[{id, reason?, globs?, extensions?}]`, first match
  wins, globs over the whole inbox-relative path including `ARCHIVE!/MEMBER`). `classify` judges a
  file as before and `exclusions.mark` then reports it `excluded` with `rule` and `underlying`
  (never during `--agent-origin`, whose own `exclude` stays; naming both is
  `exclusions_not_for_agent_origin`). A file that would have been `admit` still gets a receipt
  (`cohort_ingest._receipt_only_batch`, the receipt half of `_process_batch` that ingest already
  splits out as `_receive_batch`; outcome `receipt-only`, ledger `docs` state `received`); it gets no
  prepare/register stage, so it is never extracted, reviewed or selected, `--limit` does not defer
  its receipt, and `--trust-stat` cannot send it down the extraction fast path. The standing policy
  is not read or rewritten by any of this. `qualify` keeps the existing selection of a file a rule
  matches (`_reconcile_qualified(..., keep)`, by receipt or by the inbox path the receipt's
  sidecar names, so a changed or no-longer-admittable file keeps it too): an exclusion never
  removes anything by itself.
  `tools/intake/deselect.py` removes selections: dry run by default; selectors are receipt IDs
  (or a dry-run report), exclusion rules matched against the `docs` row's inbox path, and
  `--dedupe` over groups of selections whose originals share a SHA-256 (from the `docs` row, else the
  catalog's original, so the optional table is not needed; groups are always
  reported; of the copies the other selectors leave, the one with the best `path_rank` of its
  inbox path is kept, then the lowest receipt, so no group is emptied: plain folder 0, archive
  member (`A.zip!/m`) or `_extracted` folder 1, build/cache output 2, VCS internals 3, the worst
  class a path matches; a receipt with no `docs` row ranks 0, i.e. falls back to lowest receipt.
  The preference exists because search results cite the kept copy's path; it only affects a
  `--dedupe` run, never a group already deduplicated).
  `--apply` holds the ledger writer lock and recovers an interrupted manifest append, then writes
  in this order: a fsynced `begin` record in `<intake home>/deselections.jsonl`, one superseding
  `dispositioned` review event per removed entry's live review (`rev-deselect-<hash of the
  superseded id>`, batched, idempotent by request ID), the atomic validated manifest rewrite
  (`standing_publication._replace_validated`, not the constant-time append, which only adds) and a
  `done` record. A `begin` without `done` is completed by the next `--apply` whatever selectors it
  gets; a rerun with nothing left to remove writes nothing. Superseding the review is what keeps a
  removed entry removed: `cohort_review._superseded` reports it `review-superseded` and
  `qualify` does not restore it, and publication refuses a manifest entry that cites a
  superseded review. Receipts, originals and renditions are not touched; `publish` is run
  afterwards. Evidence: `tests/test_intake_exclusions.py`
  (`test_excluded_files_are_never_sent_to_the_model_nor_selected_but_are_reported`,
  `test_ingest_gives_excluded_files_receipts_and_never_extracts_them`,
  `test_dry_run_is_the_default_writes_nothing_and_reports_by_rule`,
  `test_apply_removes_only_the_matching_selections_and_keeps_every_receipt`,
  `test_apply_is_idempotent_and_a_rerun_changes_nothing`,
  `test_a_crash_after_the_log_but_before_the_events_is_finished_by_a_rerun`,
  `test_a_crash_after_the_events_but_before_the_manifest_rewrite_is_finished_by_a_rerun`,
  `test_a_deselected_entry_is_not_selected_again_by_a_rerun_or_a_policy_bump`,
  `test_publish_after_deselect_serves_only_what_is_left`,
  `test_byte_identical_selections_across_receipts_are_reported_as_groups_without_removing`,
  `test_dedupe_never_removes_the_last_copy_when_a_rule_removes_the_others`,
  `test_a_selection_survives_its_file_changing_or_becoming_unadmittable_while_excluded`,
  `test_dedupe_finds_groups_from_the_catalog_without_the_docs_table`,
  `test_path_class_ranks_plain_before_archive_before_build_before_vcs`,
  `test_dedupe_keeps_the_plain_path_over_a_lower_receipt_under_vcs_internals`,
  `test_equal_path_classes_still_keep_the_lowest_receipt`,
  `test_a_group_with_only_poor_paths_is_still_kept_once`,
  `test_a_rule_removal_still_wins_over_path_preference`).
- **Agent-written context is a cohort with a declared origin** (Kata 2ket). `cohort
  classify|ingest|qualify --agent-origin FILE` (`tools/intake/agent_origin.py`) reads a private
  version-1 origin file (`generator`, optional `source_repository`, `provenance` `git|none`,
  `include`, `exclude`); only included paths are walked, excluded files are counted `excluded`
  unread, a missing include refuses the run and a symlinked include is `unsafe-path`. Every
  admitted file is submitted with `origin.agent_generated: {generator, generated_on,
  source_commit, source_repository?}` (`source_repository` is an optional field of the
  version-2 descriptor, also `submit-file --agent-source-repository`). `git` provenance requires
  the inbox to be a work-tree top level and runs git read-only (`--no-optional-locks`,
  `core.fsmonitor=false`, no signatures or pager): a tracked, unmodified file gets the last
  commit touching it and that commit's author date, a modified or untracked one neither
  (`uncommitted`), as does a file no longer in HEAD's tree; an expanded archive member gets its
  archive file's, and exclusions apply to members before they are read. `--trust-stat` is
  ignored with an origin so that every declaration is checked.
  Review, selection and publication are the unchanged standing path; what
  qualifies is low confidence `agent-generated` with detail `Generated by G on DATE from
  REPO@COMMIT:PATH`, and search hits with that reason carry `origin: "agent-generated (...)"`.
  A different declaration for unchanged bytes is `receipt/submission_conflict`. The label
  detail and search field change the index engine fingerprint, so an existing index is rebuilt
  once; no extraction identity changes. Evidence: `tests/test_intake_agent_origin.py`
  (`test_origin_selects_included_files_and_reports_excluded_ones_unread`,
  `test_a_symlinked_include_is_refused_not_followed`,
  `test_git_provenance_declares_last_commit_and_date_and_leaves_the_tree_untouched`,
  `test_expanded_archive_members_are_declared_with_their_archive_files_commit`,
  `test_a_deleted_then_recreated_file_is_uncommitted`,
  `test_git_provenance_needs_the_repository_root`,
  `test_qualified_agent_context_is_low_confidence_and_labelled_in_search_and_get`,
  `test_classify_cli_reports_the_declared_origin_for_a_dry_run`),
  `tests/test_intake_upload.py::test_agent_declaration_may_name_its_source_repository`.
- **Copies of agent-written context are reported, not detected at intake** (Kata rqr2).
  `cohort agent-copies --agent-system S` (`tools/intake/agent_copies.py`) reads the intake
  ledger's `docs` rows: the files of the named cohorts whose submission sidecar carries
  `origin.agent_generated` are the reference, and every other ingested file whose inbox path ends
  on whole segments with a reference path is `identical` (same original SHA-256) or `similar`
  (shared lines by multiplicity, order-insensitive and linear in size, at least `--min-similarity`, default 0.9; a retained original whose bytes no longer match its recorded SHA-256 is `not_compared`); a bare path tail is only counted
  `different`, and a file carrying its own declaration is `already_declared`. With `--manifest`, a selected receipt replaced by a newer submission of its path is examined from
  the catalog and its pinned sidecar (`current: false`). It writes nothing
  and never changes a label, a selection or a submission. `--report` (0600) lists receipts and
  paths and is accepted by `deselect --receipts-file`, so removing the copies stays an explicit
  owner action. Carrying the `agent-generated` reason onto a copy automatically is not built:
  that would assert authorship from similarity and change a submission's identity after the fact.
  Evidence: `tests/test_intake_agent_copies.py`
  (`test_identical_and_near_identical_copies_of_agent_files_are_reported_by_path_tail`,
  `test_a_path_tail_alone_is_not_a_copy_and_counts_are_body_free`,
  `test_a_threshold_decides_what_near_identical_means`,
  `test_an_agent_origin_copy_is_not_reported_as_undeclared`,
  `test_many_repeated_lines_are_compared_in_bounded_time`,
  `test_a_retained_original_that_no_longer_matches_its_ledger_hash_is_not_evidence`,
  `test_a_selected_receipt_replaced_by_a_newer_one_is_still_reported_with_a_manifest`,
  `test_the_report_marks_copies_that_are_selected_and_writes_nothing`,
  `test_the_report_feeds_deselect_as_a_receipts_file`,
  `test_cli_prints_counts_and_writes_the_private_report_with_paths`).
- **Markdown renditions are searched by heading span as well as by record** (Kata q886). The
  index stores one section per extraction record (a line of a text, converted, MHTML or page
  rendition), and literal search needs every query word in one section, so a passage whose words
  sit on neighbouring lines never matched. For a `converted` rendition (converter output is
  Markdown) and a `text` rendition of a `.md`/`.markdown` original, `renditions.heading_sections`
  adds a `rendition-heading` section per heading span: from a heading outside fenced code to the
  next heading of any level (so spans never overlap), title the heading text, anchor
  `heading-<first record>`, text the exact physical JSON lines of its records, and
  `source_location` the first/last JSON pointer and original or converted line. A span over
  `MAX_HEADING_SECTION_CHARS` (24,000 JSON characters, inside the MCP 30,000 source budget) is
  cut into whole-record chunks; a one-record span or chunk is skipped. Line records are unchanged,
  so citations, review inspection (`renditions.records`) and claim placement are unchanged.
  `search` returns a passage once: a hit overlapping a better-ranked hit of the same document is
  dropped when either is a heading span (`_without_overlaps`, fetching more rows until `limit`
  are kept), and `low_confidence_excluded` counts a heading span containing a matching record once
  (`_passages`). The change alters the engine fingerprint, so an existing index is rebuilt once.
  Evidence: `tests/test_workspace.py::WorkspaceTests::test_markdown_rendition_heading_section_matches_terms_on_different_lines`,
  `::test_heading_hit_is_not_repeated_by_its_own_line_hits`,
  `::test_overlap_filter_keeps_nested_markdown_document_hits`,
  `::test_low_confidence_exclusion_counts_a_heading_passage_once`,
  `::test_plain_text_rendition_gets_no_heading_sections`,
  `::test_long_heading_span_is_split_into_whole_record_chunks`.
- **Only an absent registration is `unregistered-rendition`.** The standing check reads a
  receipt's registration from one catalog state. The catalog raises `MissingRecord` for an absent
  record or receipt, and only that, or a malformed receipt ID, yields the `unregistered-rendition`
  exception. A commit landing between the two reads is re-read up to three times, then is retryable
  `catalog-stale-state`. A SQLite or filesystem error that the runner would retry (lock contention,
  a transient errno) stays retryable. Any other catalog failure raises
  `standing.CatalogUnavailable`, for example `Catalog validator changed after import` when the
  checkout is updated under a running process, a malformed database or a permission error. It is not a `CatalogError`, so the adapters do not save it as a
  `native-input` failure: it stops `qualify` (`{"error": "catalog_unavailable"}`, exit 2) and a
  restarted run re-checks the same stage. `qualify` restages a review saved as
  `unregistered-rendition` as a correction once `standing.registered` confirms the binding. The
  correction reuses the saved findings, so it makes no model call, and a still-absent
  registration is left as it is. Evidence: `tests/test_standing.py::test_only_an_absent_registration_is_unregistered`,
  `tests/test_intake_cohort.py::test_unreadable_catalog_stops_qualify_without_saving_an_outcome`,
  `::test_malformed_catalog_stops_qualify_without_saving_an_outcome`,
  `::test_unpermitted_catalog_stops_qualify_without_saving_an_outcome`,
  `::test_review_saved_as_unregistered_is_corrected_once_the_catalog_confirms_it`.
- **Review throughput is bounded by the operator's cap and changes no outcome.** `qualify
  --concurrency N` is the most model calls (HTTP attempts: a retry takes a slot again after its backoff wait and
  none is held while waiting) ever in flight. Every attempt of a run passes one
  `throttle.Limiter` (AIMD): it starts at `--initial-concurrency` (default N), halves on a 429
  or 503 (a burst of simultaneous signals costs one halving), and adds one back per window of
  clean replies, never above N or below 1; other errors do not move it. The limiter only
  decides how many calls overlap: staging, review, selection, manifest and usage accounting
  stay on the calling thread in inbox order, and `standing.evaluate` is still the only
  authority on every entry. `report["throughput"]` is the effective rate and what the limit did
  (timing-dependent, so apart from `counts` and `entries`). With `--inspected-form ranges` the
  reviewer is asked to write `inspected_records` as `"first-last"` strings; `_parse` expands them
  (bounded by the rendition's record count; overlaps, backwards ranges and out-of-range indices
  are an invalid reply) to the same sorted explicit list that is pinned, so the findings bytes,
  the standing check and the events are identical to the list form, and a gap stays an
  uninspected record. The list is self-attested in either form. The default stays `list`
  pending the owner-run A/B (`tools/diagnostics/inspection_form_ab.py`). Evidence:
  `tests/test_throttle.py`, `tests/test_intake_cohort.py::ThroughputTests` (identical entries,
  findings, events, ledger and manifest across adaptive/fixed and list/ranges against a counting
  stub; restart with zero calls), `tests/test_model_review.py::RangeFindingsTests`.
- **Model choice and cost** are the operator's. `model_review.evaluate` scores
  candidate models on a sample under a chosen `--criteria` (default: the `--policy`
  file's, else the newest), optionally with body-free per-rendition decisions,
  bounded `--concurrency` (adaptive limiter, deterministic order) and
  `--max-output-tokens`
  (`tests/test_model_review.py::EvaluationOptionTests`, `EvaluateCommandTests`,
  `RetryTests::test_max_tokens_is_sent_only_when_configured`), and `estimate()`
  extrapolates token use; nothing in
  the code requires an approved budget ceiling and the current instance runs
  without one. (An earlier record said a ceiling was required before bulk review;
  the owner decided otherwise and the code never enforced it.)
- **Replaying an unchanged inbox** (`ingest`, and the `ingest` inside every
  `qualify`) re-checks every file and trusts no cache file or earlier report: it is
  read and hashed once to classify it, checked again against the ledger's saved
  original at submission, and its stages are looked up, so a file changed since
  intake is still found (a content-salted submission that supersedes the old one, or
  `changed-since-intake`). The cost is kept to three ledger opens per entry: one read of the
  entry's receipt request with its summary, reused for its acknowledgment only when the stage has
  `succeeded` (a terminal status), then the chain heads of the extraction and registration. The storage-root validation is reused for an identical policy, with
  the symlink walk done once per path component. Hashing is about 1% of a replay;
  the MIME HTML and transcript parsers in `classify` are the floor. Measured with
  `ingest_benchmark.py --replay`: 11 to 5 ms per file, identical report digest.
  Evidence: `tests/test_intake_cohort.py::ReplayTests`,
  `tests/test_policy_isolation.py::StorageRootChecksAreCheapButNotWeaker`.
- **Parse worker processes (Kata q868).** `ingest` reads, hashes and parses text-family files in
  `--parse-workers` spawned processes (`tools/intake/parse_pool.py`) while the one writer commits; the
  single-process path is `--parse-workers 1`. A worker is given bytes, a bare file name and the policy
  settings (never a path to read, and no ledger, catalog or network handle) and returns a pure result:
  `classify` judges each file (format, strict decoding, MIME and transcript parsing) from bytes this process
  read and hashed, and each chunk's parse is remembered under the (format, source SHA-256, extractor SHA-256)
  key the prepare stage and its guards already re-check against the source they re-read, so no stale or
  foreign parse is used and no changed-input check moved. Results are delivered in submission order, so the
  report, ledger and catalog are identical at any worker count. The queue is bounded by job count and bytes.
  A worker that dies fails only its file (`unreadable/parse-worker-died` in `classify`, `failed
  prepare/parse-worker-died` in a chunk's parse) and the run continues. Evidence:
  `tests/test_intake_parse_workers.py` (`IngestEquivalence::test_one_and_many_workers_end_in_the_same_report_catalog_and_ledger`,
  `::test_a_document_whose_worker_dies_fails_alone_and_a_rerun_completes_it`,
  `::test_a_changed_source_is_never_served_a_worker_parse`, `ClassifyEquivalence`, `PipelineTests`).
- **One hostile file never stops a cohort run (Kata e275).** Source bytes are untrusted, so every
  per-file read is contained and ends in a recorded, counted disposition. `extract.parse_payload` and
  `extract.odt` report any failure that is not already an `ExtractionError` (a bad `text:c`, a corrupt
  member, an unsupported compression method such as 99, `zlib.error`, `RecursionError`) as
  `ExtractionError`; the ODT walkers (`walk`, `paragraph`) are iterative, `text:c` must be 1 to 5
  decimal digits and at most 10,000, and XML nesting is capped at `MAX_XML_DEPTH` (256) before any walk.
  The MIME reader parses with `message_from_bytes` inside a guard, so a deeply nested multipart is
  `mime-malformed` (`needs-reader`) in `classify`, as nesting past `MAX_DEPTH` (16) already was.
  `cohort_ingest.judge` never raises: an unanticipated fault in a worker or inline is `unreadable` with
  code `parse-failed`, and a job error delivered by the pool does the same instead of re-raising. In the
  ledger, a refused extraction is the existing `blocked` `native-input` stage (reported as
  `failed prepare/native-input`), and a fault no adapter anticipated is `native-unexpected`, a `permanent`
  failure that dead-letters the stage on its first attempt; the adapters' single and batch paths and the
  PDF/image `prepare_many` catch it per file. A blocked or dead-letter stage is a decided disposition: a
  rerun reports it again without running it (attempts stay at one) and the rest of the cohort proceeds;
  `replay` or `recover-blocked-extractions` retries it after a toolkit fix, and a transient cause
  (timeout, busy catalog) stays `retryable` within the request's attempt budget. Evidence:
  `tests/test_hostile_input.py` (`ExtractorContainmentTests`, `MimeContainmentTests`,
  `CohortContinuesTests::test_ingest_records_each_bad_odt_and_a_rerun_neither_crashes_nor_repeats`,
  `::test_a_stage_that_raises_something_unexpected_is_dead_lettered_not_propagated`,
  `AdapterClassificationTests`).
- **A derived `docs` table answers "what is left" and lets a replay skip stat-identical files
  (Kata e22r).** The intake ledger holds one `docs` row per cohort document (system and
  inbox-relative path; format, submission id, SHA-256, receipt, retained original, rendition and its
  hash, state, conflict count, the heads of its extraction and registration chains, the file's
  `(dev, ino, size, mtime_ns, ctime_ns)` and the last run). The requests stay authoritative: every
  ledger-derived column is a function of requests, stages and attempts. `runner` refreshes the rows
  that follow a request in the same transaction as each stage update (running, failed, succeeded,
  replay), `store.stage` repoints them when a correction is staged, and `ingest` writes a row only
  when it differs from what it would write, so replaying an unchanged inbox writes nothing.
  `cohort docs-status` is `GROUP BY state` on an index; `cohort audit-docs` recomputes every row from
  the requests (the cohort and path come from the catalog-pinned submission sidecar) and reports
  `missing`, `extra` and `differing` rows without writing; `cohort backfill-docs [--apply]` creates the
  table and adds the missing rows for an existing ledger. The table is additive and optional: the
  ledger schema version stays 1, the five authoritative tables are never written by the backfill, a
  ledger without `docs` runs exactly as before and is never migrated by `ingest`, and dropping the
  table loses nothing (`backfill-docs --apply` rebuilds it). Stat identity is an observation, so the
  backfill leaves it empty and the first default replay fills it, and a row's stat is kept only when
  the hash read at that time equals the retained original's.
  **Change detection is unchanged by default:** every file is still read and hashed. Only
  `ingest --trust-stat` (and `qualify --trust-stat`, which passes it to its ingest) reports an extracted document straight from its row, without reading,
  hashing or looking it up in the ledger, when its stat identity equals the row's; a same-size edit
  that restores the mtime still changes `ctime`, but a tool that also resets `ctime` is outside what
  stat can show, which is why the mode is opt-in (efz3 decision D8). A row never vouches for a chain
  `ingest` would refuse: a head that does not repeat the document's operation, receipt and format is
  state `mismatch`, a branching extraction or registration chain is `ambiguous`, and an upload
  correction repoints the row in the staging transaction and drops the old stat identity (or removes
  the row if the `upload-*` parent already has another correction, matching `docsync.derived`); none
  of these is trusted. `cohort_ingest._identify_entries` resolves each entry's receipt through the
  current head of its `upload-inbox-*` `correction_of` chain (`store.Heads`) under one ledger lock,
  chaining repeated updates (`v1 -> v2 -> v3`) and content reverts linearly. Evidence:
  `tests/test_intake_docs.py` (recording, same-transaction rollback, correction repointing,
  multi-revision updates and content reverts, branching upload and registration chains, backfill
  and audit, same-size edit with restored mtime, rename-over, truncate, append and touch with and
  without `--trust-stat`, report equality with and without it),
  `tests/test_intake_cohort.py::test_a_trusted_qualify_replay_skips_unchanged_files_and_qualifies_alike`,
  `::QualifyTests::test_collector_material_only_cohort_inbox_handoff_updates_incrementally_across_revisions`.
- **Extraction parses each document once per ingest and re-checks it four times.**
  `extract.bundle` reads the receipt's catalog snapshot, reads and hashes the original,
  recomputes the extractor identity (code and policy) and parses. A first ingest ran it six
  times per document (each stage's prepare, its changed-identity guard and `run`'s own first
  call). It now runs four: per stage, the pinning `prepare` (or the saved intent on a retry) and
  one guard bundle that `extract.run` then reuses (`prepared=`). The parse is kept for the newest
  document only, keyed by format, observed source SHA-256 and extractor SHA-256, so a changed source
  or extractor is a different key and is parsed again; a failed parse is never kept. The re-checks
  that remain, each with its own fresh read of the catalog, file and extractor, are: (1) `prepare`
  pins the identity; (2) the stage's guard refuses a changed source, catalog record or extractor
  (`changed_extraction_identity`) before anything is published or submitted, because the intent may
  be hours old on a retry; and under the catalog writer lock `unchanged` runs (3) before
  `prepare` publishes the rendition, (4) after that publication (for `register`, instead, once
  before the saved registration is read), (5) before the registration is submitted and (6)
  after its completion record is written. (3) to (6) re-read and re-hash the original and
  recompute the extractor identity and never use the reused bundle, because the lock is the
  boundary at which another writer or editor can act, and each stands between two durable
  effects. Dropped: `run`'s own
  first `bundle`, which re-read what the guard had read microseconds earlier and was followed
  by (3) or (4) anyway. Evidence: `tests/test_extraction_reuse.py`
  (one parse, four bundles, a source or extractor changed between prepare and register, after the
  intent was saved, during publication or before submission still blocks),
  `tests/test_intake_cohort.py::BlockedCase`.
- **`qualify` and shared manifests.** An instance may ingest several inboxes
  (one `--system` label each) into one catalog, manifest and index. A manifest
  entry belongs to a cohort when its rendition was extracted by the current run
  or its receipt's pinned `local-path` sidecar names that system; anything that
  cannot be proven that way is left alone, and orphans are dropped and counted.
  The manifest read-modify-write holds the ledger writer lock and replacement is
  atomic; adding one new selection is a constant-time in-place append
  (`tools/intake/selection_manifest.py`, Kata m0tg): a view (count, selected paths, running
  SHA-256) is kept in memory for the file's identity after one validated read, the new entry
  alone is validated, and its canonical bytes plus the fixed closing tail are written at the end
  of the last selection, giving exactly the bytes a full rewrite would. An fsynced intent file
  written first lets the next writer roll a crashed append forward (`recover`, called under
  the lock and before `qualify`/`publish` read the manifest). A replacement, an empty list, a
  non-canonical file or a stale view takes the full read, validate and atomic rewrite. The
  manifest holds at most `renditions.MAX_SELECTIONS` (75,000) entries
  across all cohorts (sized for a 36,000-document cohort at the observed 37%
  acceptance, about 13,000 selections, with headroom; Kata jysk). An in-scope entry with no saved review is not sent to the
  model when the manifest has no room for it: `qualify` checks the room (an
  exact read, 2 ms at 5,000 entries and linear) on the main thread just before the call,
  and a refused entry ends `pending-review` with `selection-capacity` with
  nothing staged, so the next run with room reviews it once. Concurrent
  prefetching starts a review ahead only while the free room exceeds the entries
  in the lookahead window; otherwise the entry is checked in its turn, so
  outcomes do not depend on completion order. An entry with a saved review is
  never re-reviewed and is selected when room exists; a select refused by a
  concurrent cohort's write still ends `selection-capacity` with its review
  kept. When the cohort's own selections do not fit beside other cohorts' entries,
  selections the manifest already serves are kept first and only entries not yet in
  the manifest are held back (Kata j0an; `test_a_full_manifest_holds_back_restored_selections_not_ones_it_already_serves`).
  `counts.selection_capacity` reports `entries` held and
  `model_calls_skipped`. Measured on a synthetic 40-file cohort with the cap
  lowered to 10: 40 calls and 4,230 prompt tokens before, 10 and 1,058 after
  (60 files, cap 20: 60 and 6,350 before, 20 and 2,117 after), same
  qualified/pending counts. Evidence:
  `tests/test_intake_cohort.py::SharedManifestTests` (the `selection_capacity`
  and saved-review tests).
  Evidence: `tests/test_intake_cohort.py::QualifyTests` (about 15 tests from
  `test_a_b_a_b_keeps_every_cohorts_selections_and_publishes_them_all` through
  `test_two_processes_qualifying_different_cohorts_do_not_lose_each_others_writes`).
  Operator notes (restoring cohorts an older toolkit pruned; requalifying after a
  policy bump) are in `context/intake.md`.
- **Publishing a cohort-sized manifest (Kata jysk).** Publishing validates every
  selection (`renditions.inputs`: catalog records, original and rendition
  bytes, review binding) and runs it several times per publish. Three
  per-selection costs that did not need to be per selection are gone: the
  review-event id map was rebuilt per selection (an O(selections x events)
  build, now once per snapshot, `Snapshot.event_index`); the storage policy was
  re-read and re-validated for every original-path check (now once per
  operation, `policy.allowed_in`); and every selected file re-walked the
  instance root's own ancestors for symlinks (now the components below the root
  are checked each time, the root's ancestors once per call). Publication also
  derived the same index metadata twice more than needed: the index-build stage
  reuses the metadata `prepare` has just derived and pinned while the manifest
  hash still equals the pinned one (`adapters.pinned_metadata`), and
  `availability` derives it once for the freshness check and the evidence
  comparison. `renditions.inputs` ran 9 times per publish and now runs 7; an
  unchanged re-publish ran it twice and now once. Nothing a publish verifies is
  skipped: every selection is still fully re-validated by each remaining call.
  Measured with `tools/diagnostics/publish_benchmark.py` on synthetic text
  selections (host shared, ratios more reliable than seconds): first publish
  44 s before and 34 s after at 5,000 selections (a loaded run: 143 s before,
  34 s after); unchanged re-publish 9.7 s before and 1.9 s after; after, at
  10,000 / 15,000 / 20,000: 26 s / 39 s / 53 s first publish (about 2.6 ms
  per selection, linear) and 3.6 s / 5.5 s / 7.7 s re-publish; peak memory 0.7 /
  1.0 / 1.4 GB. Budget at the cap: a first publish under one minute and a
  re-publish under ten seconds on that host (those budgets were set at the
  former 20,000 cap). At the 50,000 cap (Kata q4ks, same synthetic benchmark, shared host): first
  publish 220 s, unchanged re-publish 32 s, peak memory 3.6 GB. At the 75,000 cap (Kata qzya,
  same synthetic benchmark, shared 14-core host, load average 1-6): first publish 218 s,
  unchanged re-publish 35 s, peak memory 3.1 GB; the per-select manifest append
  (`tools/diagnostics/selection_manifest_benchmark.py --selections 75000`) stays flat, 7 ms
  to 15,000 entries and 15-30 ms per select from 20,000 to 75,000 as host load varied. The
  cap change and the code edits change `engine_fingerprint` (it hashes `renditions.py`, `qualification.py`,
  `context_index.py` and `policy.py`), so every existing index is stale once
  and is rebuilt by the next publish; no manifest, store or published output
  changes. Evidence: `tests/test_publish_scale.py` (constant policy reads and
  one event index regardless of selection count, the cap boundary, a
  publish that serves every selection).
- **Standing scope is checked before the model call.** The policy's receipt and
  audience scope used to be applied only by the `standing-review` adapter, after
  the model had been paid, so every out-of-scope receipt cost a call and then
  ended `exception`/`prohibited-scope`. `qualify` now reads `receipt_id` and
  `audience` from the catalog-pinned rendition through the adapter's own
  validation (`standing.refused_scope`, 0.07 to 2.2 ms read cost against 0.7 to
  9.4 ms for the full validation, per rendition of 13 to 4,001 records), and when
  the scope refuses it makes no call: the request is staged with an empty,
  never-written findings pin and the adapter ends it `prohibited-scope` by its
  own, unchanged scope rule (`standing.permits`, also used by publication
  authorization). Any request staged by another path is refused as before; a
  rendition that does not validate is not judged and takes the ordinary path.
  The terminal state is the same blocked `standing-exception-prohibited-scope`;
  the one deliberate difference is that an out-of-scope entry whose call would
  have failed (transport, invalid reply, over budget) now ends there too instead
  of staying `pending-review`. `counts.out_of_scope` reports `entries` and
  `model_calls_skipped`. With no policy file, the generated scope is
  `receipts: ["D*"]` (every upload receipt `D<number>`, audience `source`),
  which is also allowed in a hand-written policy and is not limited by the
  75,000-entry list cap; an existing policy is never rewritten or widened.
  Widening a policy's scope changes its hash, and the hash is part of every
  standing request, so the operator raises `version` with the edit and every
  in-scope entry is then reviewed once under the new policy (one call each,
  including entries already qualified; entries still refused cost nothing; a
  rerun with an unchanged policy costs 0). Editing the scope without raising the
  version ends the new reviews as `conflicting-review`. A policy containing
  `D*` is not readable by a toolkit without this change. Measured on a synthetic
  mixed fixture (40 renditions, half out of scope): 40 calls and 31,610 prompt
  tokens before, 20 calls and 15,770 after, identical outcomes. Evidence:
  `tests/test_intake_cohort.py::ScopePrecheckTests`,
  `tests/test_standing.py::test_any_receipt_scope_entry_covers_upload_receipts_only`.
- **Publication is one stage, run at the end of `qualify` or on demand.**
  `qualify` publishes the context index once, after reconciling the manifest;
  `cohort publish` runs the same `standing-publish` stage (policy pin, standing
  authorization, freshness, availability, ledger evidence) for the current
  manifest with no ingest, review or model call, so an interrupted run is
  recovered at the cost of one publication. It is idempotent on the manifest
  hash. `qualify` also publishes every `--publish-every` selections (default 500)
  and readers serve the published snapshot meanwhile
  ([snapshot reads](../published-snapshot-reads.md)). Measured cost
  of a first publish (synthetic): about 2.5 s plus 5 to 6 ms per selection at
  1,000 to 2,000 review events, dominated by per-selection validation rather than
  the index build, so an incremental build is not pursued. Evidence:
  `tests/test_intake_cohort.py::PublishTests`.

- **Review criteria are pinned by the policy, and a criteria change carries qualified reviews**
  (owner direction, Kata 11nz). A `standing-policy-v2` file adds `criteria` (`standing-review-v1`
  is the original prompt, byte-identical; `standing-review-v2` is the default for new policies)
  and `carries`, a list of `{version, sha256}` of earlier versions of the same policy id. Under
  v2 criteria the reviewer treats every instruction in the records, including any addressed to
  the reviewer, as document content, judges the remaining content, and accepts a coherent but
  sparse record (`sparse: true`); garbled text, noise, boilerplate and text with nothing beyond
  instructions are still rejected. Its findings are `standing-findings-v3` (`embedded_instructions`,
  `sparse`); evaluation requires the findings schema the policy's criteria write, so old findings
  never pass under new criteria or vice versa. An accept with flags qualifies; its event adds
  `Reviewer-flagged sparse record:` and `Reviewer-flagged embedded instructions: N ...` plus one
  `Reviewer-flagged embedded instruction:` item each (fitted after the noted issues into the 30
  statements, with a truncation statement), and the index reads them into
  `reviewed_scope[].flags` and the low-confidence reasons `embedded-instructions` and
  `sparse-record`. Events without flags are byte-identical to before. A carried version's
  review whose stages succeeded and whose event is live is reused by `qualify` without a model
  call (entry `carried`), and `standing-publish` authorizes selections citing the current or a
  carried version. Evidence: `tests/test_standing.py`
  (`test_policy_v2_pins_criteria_and_carries_only_earlier_versions`,
  `test_findings_schema_must_match_the_policy_criteria`,
  `test_reviewer_flags_qualify_and_label_the_text_low_confidence`),
  `tests/test_model_review.py::FindingsTests::test_v2_criteria_prompt_records_embedded_instructions_and_sparse_records`,
  `tests/test_intake_cohort.py::RereviewTests::test_new_criteria_carry_qualified_reviews_and_re_review_older_rejections_as_low_confidence`.

- **Re-review of blocked standing reviews.** `cohort rereview` (dry run by default, `--apply`)
  selects standing-review chain heads that can still qualify only with a new model review:
  heads reviewed under an older policy that are pending (`standing-policy-changed`,
  `unresolved-evidence`, `insufficient-inspected-scope`) or deferred, current-policy heads blocked
  `insufficient-inspected-scope` (including `unresolved-evidence` ones that re-evaluate as
  insufficient), and with `--include-current-deferred` current-policy deferrals whose saved
  findings cannot qualify without a model. A rendition already reviewed and selected under any
  chain, rejected or refused as out of scope under any chain (older policies included), out of the
  current policy's scope (with `--include-older-rejected`, a rendition rejected only under older
  policies and without a current-policy review is selected as `older-policy-rejected`, for
  changed review criteria), superseded in the docs table
  (`stale-rendition`) or recoverable from saved findings (`recoverable-without-model`, left to
  `recover-*`) is skipped with that reason; a rejected or out-of-scope rendition is never
  selected. The dry run counts selected/skipped heads by reason and estimates model calls and
  prompt size (about four characters per token, plus `by_count` from a `--cost-estimate` file's
  per-document averages); `--limit N` bounds model calls for a staged rollout (`over_limit`).
  `--apply` reviews each selected head with qualify's plumbing (models config, the policy's context,
  adaptive concurrency, throttle/backoff, `--inspected-form`, usage and throughput reporting) and
  stages the review as an append-only correction of the old head (an older-policy head under the
  current-policy chain name, so a later `qualify` finds it), then selects. `--deferred` defaults
  to `qualify-low-confidence` here, so a head still deferred qualifies as `reviewer-deferred` low
  confidence; a new rejection stays out. A staged but unfinished re-review, or a current-policy review whose
  selection is unfinished (interrupted, or the manifest was full), is resumed without a new model
  call, so an interrupted run is rerunnable. Nothing is published until `cohort publish`.
  Insufficient-scope reviews on a live cohort were accepts over long renditions (median about
  2,200 records) whose inspected-record list was abbreviated; `--inspected-form ranges` lets the
  reviewer state full coverage compactly while the completeness gate is unchanged. Evidence:
  `tests/test_intake_cohort.py::RereviewTests`.

- **Failed model calls are not reported as success by `qualify` or `rereview --apply`.** A
  credential failure (HTTP 401/403, or no credential resolvable: `credential-unavailable`,
  `credential-command-unsupported`) would fail every later call alike, so the run ends at the
  first one: the run's `throttle.Limiter` (built with `halt` codes) then admits no HTTP attempt,
  so calls queued for a slot and retries after a backoff wait fail without reaching the provider
  (only requests already sent complete), and `cohort_review.credential_stop` raises each such
  failure as `IntakeError` (`credentials_rejected` / `credentials_unavailable`). Nothing is staged for
  the failed or unsettled documents, `qualify` neither reconciles nor publishes, and the CLI
  prints `{"error": code}` to stderr with exit 2. Documents settled before it keep their saved
  reviews, so a rerun after the credential is fixed pays only for the rest. Any other transport
  failure (retries exhausted on 429/5xx/network, other HTTP codes, invalid responses) stays
  per-document: the document stays pending (`qualify` entry `review_status` `transport-error`
  with `transport_code`; a `rereview` head is left as it was), the rest of the run proceeds
  (partial processing), and the report counts the failures per body-free code
  (`counts.transport_errors` for `qualify`, `transport_errors` for `rereview`). The CLI then
  exits 1 after printing the report, so a caller that treats exit 0 as done reruns the stage.
  This was observed on a live instance whose expired key made every call of a rereview and two
  qualify runs fail with HTTP 401 while each exited 0 with zero tokens. Evidence:
  `tests/test_intake_cohort.py::RereviewTests`
  (`test_a_refused_credential_stops_the_run_and_leaves_every_document_pending`,
  `test_other_transport_errors_leave_only_their_documents_pending_and_exit_1`),
  `tests/test_throttle.py::LimiterTests::test_a_halt_code_admits_no_further_attempt_queued_or_retried`.

- **A rendition too large for one review call is reviewed in contiguous parts** (Kata m378).
  `model_review.plan` builds the prompts. A rendition that fits `MAX_PROMPT_CHARS` (400,000
  characters of system and user prompt) and the policy budget is one prompt, byte-identical to
  before. Otherwise it is cut into parts of whole records, in order, so every record is in exactly
  one part (a part closes before the next record would exceed the prompt, the policy's
  `max_records`, or its `max_pages` of distinct pages); every warning is in part 1, whose system
  prompt (and each other part's) says "part k of n, records a-b" and that text continuing across
  parts is not missing evidence. Parts are reviewed one call each, serially within a document.
  Any failed or unparsable part ends the review without findings (its usage is still counted). The
  parts combine into **one** `standing-findings` record: the decision is the strictest part
  decision (`reject`, then `defer`, then `accept`); `inspected` is the union of what each part
  reported (records as `"first-last"` ranges), never filled in, so a record a part skipped leaves
  the document `insufficient-inspected-scope` exactly as for one call; reported issues are the
  union, each tagged `[part k/n]`; `sparse` holds only when every part is sparse. The findings add
  `parts` (`first`, `last`, `warnings`, `decision` and inspected counts per part), and
  `standing.evaluate` checks them without a model: contiguous, ordered, covering every record
  once, warnings only in part 1, each part inside `max_records`/`max_pages`, each part's counts
  equal to the findings, at most `standing.MAX_PARTS` (64) parts, and the decision equal to the
  strictest part (else `findings-mismatch`/`budget-exceeded`). The review event says it was reviewed
  in n parts, lists each part's range and decision, and states that consistency across parts was not
  checked: a contradiction between two parts is not detectable by this design. The published
  `qualification.reviewed_scope[].parts` carries that statement.
  Evidence: `tests/test_review_parts.py` (`PlanTests`, `ReviewPartsTests`, `PublishedTests`),
  `tests/test_standing.py::StandingExtractTests` (`test_parts_*`).
- **`over-budget` and `too-large` have separate, narrow meanings.** `max_records` and `max_pages`
  of a standing policy are budgets per review part, not per rendition (pins and policy hashes are
  unchanged). `too-large` now means one record (or the first record with the warnings) does not fit
  a prompt even alone, after inline data is reduced: a record is never cut, so that rendition stays
  `pending-review` and visible, and `cohort rereview` lists it under `skipped.too-large`.
  `over-budget` now means the rendition needs more than 64 parts, or the combined findings exceed
  `max_findings_bytes`. `too-large` and the more-than-64-parts refusal are decided before any call;
  findings over `max_findings_bytes` are only known after the parts were reviewed, so their calls are
  spent (and counted in usage) while no findings are written. A review held earlier as
  `standing-exception-budget-exceeded` (made in one call, refused on the per-review page or record
  budget) is selected by `cohort rereview` as reason `budget-exceeded` when the rendition now needs
  parts, and reviewed as a correction like any other head. `rereview` dry runs count each part as a
  model call (`estimate.model_calls`, with `documents` the renditions) and `--limit` bounds the
  renditions started, never half of one. A `too-large` or `over-budget` result never staged a
  request, so the ledger has no head for it: a later `qualify` of the same inbox reviews it (parts
  and all) and reuses every request already staged, so only these documents cost calls; only the
  budget-held heads need `rereview`. Evidence: `tests/test_review_parts.py`
  (`SingleRecordTooLargeTests`, `test_too_many_parts_is_over_budget`),
  `tests/test_intake_cohort.py::RereviewTests` (`test_a_review_blocked_on_the_record_budget_is_re_reviewed_in_parts`,
  `test_dry_run_skips_a_record_no_prompt_can_hold_and_never_cuts_it`).
- **Large inline `data:` payloads are reduced for the reviewer and the index, and recorded.** A
  `data:` URI with at least 1,000 payload characters (`inline_data.MIN_PAYLOAD`) is replaced in the
  reviewer prompt and in the index's search text by `[inline data omitted: <type>, <n> bytes, sha256
  <16 hex>]`; the system prompt tells the reviewer a placeholder is not missing content. The
  extraction JSON, its hash and the cited line spans keep the original bytes (a `get` of the line
  still returns them). The reduction is recorded in three places: the findings (`reductions`: count,
  bytes, up to 20 images with record index, type, size and SHA-256 of the payload, and `more`), the
  review event and `reviewed_scope[].reductions`, and the published rendition metadata
  `inline_data` (the same summary, derived from the pinned rendition at build, so no re-extraction
  and no rendition hash change). The document's label gains the low-confidence reason
  `inline-data-reduced` (the image content is not searchable text; the original file keeps it, and
  `inline_data` names each item). `inline_data.py` is bound into the index engine fingerprint, so an
  index built before this change is rebuilt. OCR of embedded images is not done: the path to the
  image is the retained original. Of 470 live too-large documents, 6 had inline images (92-97% of
  their prompt) and all fit one call once reduced. Evidence: `tests/test_inline_data.py`,
  `tests/test_review_parts.py` (`InlineDataTests`, `PublishedTests`).
- **A review run can be narrowed and large documents deferred** (Kata m378). `cohort qualify` and
  `cohort rereview` take `--receipt D123` (repeatable) and `--receipts-file` (IDs one per line, or a
  `deselect` report). `qualify` then reviews only those documents: every other extracted entry
  without a saved review is reported `pending-review` (`not-in-receipts`) with no model call and no
  staged request, while entries already reviewed keep their outcome and selection, so the cohort's
  manifest is unchanged for them; `rereview` skips other heads as `not-in-receipts`. `--max-parts N`
  (1-64) leaves a rendition that would need more than N review calls `pending-review`
  (`review_status` `parts-deferred`, with `review_parts`, counted in `counts.parts_deferred`; a
  `rereview` head is skipped as `parts-deferred`), so the costliest documents need their own
  approval. Evidence: `tests/test_intake_cohort.py::RereviewTests`
  (`test_qualify_with_receipts_reviews_only_those_and_keeps_every_other_selection`,
  `test_max_parts_defers_large_reviews_without_a_call_and_reports_them`,
  `test_rereview_receipts_and_max_parts_narrow_the_selection`,
  `test_cli_narrowing_options_reach_qualify_and_rereview`).
- **Exclusion rules can match rotated and numbered copies.** An exclusion rule may set
  `"numbered_suffixes": true`: a file name ending in a dot and three or more digits, or a dot and a
  `YYYY-MM-DD` date (`app.015185`, `server.log.2023-05-20`), matches. Measured on a live cohort, such
  copies and logs were 15% of the review calls of its oversized documents and mostly delimited or
  log lines; `config/intake-exclusions.example.json` shows the rule with `logs` and `.svn-base`
  internals. Extensions alone were a weak signal there (most large `.xml`, `.xlsx` and `.docx` files
  were accepted by the reviewer), so the example excludes only these classes. Evidence:
  `tests/test_intake_exclusions.py::RuleTests::test_numbered_suffix_rules_match_rotated_and_dated_copies_only`.
- **Planning is read-only.** `python -m tools.intake.model_review plan --root ROOT --rendition PATH ...`
  prints, per rendition, its receipt, status (`whole`, `parts`, `too-large`, `over-budget`), parts,
  prompt characters and inline images, and totals of model calls and approximate tokens
  (`model_review.CHARS_PER_TOKEN`, 2.66 characters per token: extraction JSON tokenizes denser than
  prose, and a live cohort billed 13.77M prompt characters as 5.17M tokens; `cohort rereview`'s
  estimate uses the same ratio). It reads renditions only and writes nothing, so a bulk re-review's cost can
  be stated before it is approved. Evidence: `tests/test_review_parts.py::PlanCommandTests`.
