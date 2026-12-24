# Focused test loop and seeded fixtures (Kata jj50)

Descriptive: how a maintainer or coding agent runs the part of the suite an edit can affect, and the one fixture
pattern that keeps the slowest stdio-server tests cheap without sharing mutable state. Audience: trusted
maintainers and agents. Focused success is development feedback only; **the full suite and CI remain the delivery
gate** (`.github/scripts/run_tests.py` with `.github/expected-skips.txt`, unchanged).

## Run one test or one group

Set up the checkout's own `.venv` as the [README](../../README.md#development-and-agent-worktrees) describes
(editable `./tools/context-mcp` install; never skip MCP tests). If the shell exports `PYTHONPATH`, install and run
with `env -u PYTHONPATH`: otherwise pip sees `jsonschema`/`referencing` as already satisfied from that path and does
not install them into the `.venv`, and the reader subprocesses the MCP tests start then fail with
`Install ./tools/context-mcp in a local environment`.

```sh
.venv/bin/python -m unittest tests.test_mcp_selection_boundary                  # one module
.venv/bin/python -m unittest tests.test_mcp.MCP                                 # one class
.venv/bin/python -m unittest tests.test_mcp.MCP.test_mcp_uses_instance_local_selection_and_storage_roots   # one test
.venv/bin/python -m unittest tests/test_throttle.py -v                          # a path works too
.venv/bin/python -X dev -W error::ResourceWarning -m unittest tests.test_cards  # CI's leak checks, one module
```

Group commands below are shell globs of test files. A glob with no match is passed through literally and fails
with an import error, and a selection that runs nothing (`-k` matching no test, or an empty module) exits 5
(`NO TESTS RAN`), so a typo cannot pass silently. Add `-v` for names, `--durations 10` for the slowest tests,
`-f` to stop at the first failure.

| Group | Edit area | Command (from the checkout root) |
| --- | --- | --- |
| stores | catalog, review-event, learnings, cards, contradictions, corrections stores; backups; integrity; durability; validation cost; selection manifest | `.venv/bin/python -m unittest tests/test_catalog_*.py tests/test_review_event_*.py tests/test_store_*.py tests/test_stores.py tests/test_sqlite_store.py tests/test_backups.py tests/test_corrections*.py tests/test_learnings.py tests/test_cards.py tests/test_contradictions.py tests/test_integrity*.py tests/test_file_identity_locks.py tests/test_validation_*.py tests/test_validity.py tests/test_selection_manifest.py tests/test_instance_*.py tests/test_authority_store_upgrade_paths.py tests/test_usage_log.py tests/test_durable.py tests/test_policy_isolation.py` |
| intake | ingest, cohort, evidence batches, standing review, publication, extraction and format conversion, progress view | `.venv/bin/python -m unittest tests/test_intake.py tests/test_intake_*.py tests/test_standing.py tests/test_model_review.py tests/test_review_parts.py tests/test_hostile_input.py tests/test_extraction_reuse.py tests/test_publish_scale.py tests/test_incremental_publication.py tests/test_progress_*.py tests/test_upload_planning.py tests/test_omission_visibility.py tests/test_retirement.py tests/test_throttle.py tests/test_convert.py tests/test_mhtml.py tests/test_inline_data.py tests/test_office_runtime.py tests/test_pdf_*.py tests/test_docling.py tests/test_docling_worker.py tests/test_format_coverage.py` |
| retrieval | search, anchors and citations, paging, answer check, published snapshots, Silver projection and queries | `.venv/bin/python -m unittest tests/test_anchor_*.py tests/test_preamble_index.py tests/test_paging.py tests/test_answer_check.py tests/test_conflicts.py tests/test_retrieval_diagnostics.py tests/test_evals.py tests/test_evidence.py tests/test_published_snapshot.py tests/test_snapshot_reader.py tests/test_status_statistics.py tests/test_overlay_helpers.py tests/test_rendition_cold_path.py tests/test_retriever_eval.py tests/test_silver_projection.py tests/test_silver_queries.py tests/test_silver_eval.py` |
| substrate | `local` and `docbank` backends, identity map, parity gate | `.venv/bin/python -m unittest tests/test_substrate_*.py tests/test_docbank_*.py tests/test_identity_map_eval.py tests/test_parity.py tests/test_retrieval_compare.py` |
| mcp | the stdio and remote MCP adapter, its tools and audit log, preflight, omission lookup | `.venv/bin/python -m unittest tests/test_mcp.py tests/test_mcp_*.py tests/test_*_mcp.py tests/test_omission_lookup.py tests/test_preflight.py` |
| release | packaging, clean-copy kit, container entrypoint, docs and license shipping, workspace contracts | `.venv/bin/python -m unittest tests/test_packaging.py tests/test_container.py tests/test_documentation.py tests/test_license.py tests/test_workspace.py` |

Every `tests/test_*.py` module belongs to exactly one group. A new module goes in the group of the code it tests
and gets added to that row. Intake, mcp and substrate runs are the slow ones (they start real servers and builds);
run the single module or class for the code you touched first, the group before you push.

## When to widen the run

- A change to a shared helper (`tools/catalog`, `tools/review_events`, `tools/policy.py`, `tools/package.py`,
  `tools/context_index`, `tests/support.py`) reaches several groups: run the groups that import it, then the full suite.
- Storage definitions or the release file list: run `stores` and `release`, regenerate schema snapshots, and run
  `ruff` as CI does.
- The MCP adapter (`tools/context-mcp`) or anything it shells out to (`context_index`, `silver`, reader CLIs): run `mcp`
  and the group that owns the reader.
- Before pushing a branch always run the full suite, or leave it to CI, and the CI lint job.

## What the focused loop does not cover

- Tests that need a provisioned runtime skip locally (Docling and LibreOffice real-runtime tests, `docbank`-binary
  tests). `.github/expected-skips.txt` names exactly the skips CI allows; the `LibreOffice runtime` workflow runs the
  office tests with an empty skip set. A focused run that shows only those skips is normal; any other skip is a failure
  to investigate, not an acceptable result.
- `test-no-dbpage` (a SQLite without `sqlite_dbpage`), the Python 3.15 and debug-allocator legs, and the package smoke
  test run only in CI and the nightly workflow.
- Scale and contention tests (`tests/test_*_scale.py`, `tests/test_intake_ledger_scaling.py`, the publication and
  lock-contention modules) are inside `stores`/`intake` and run in the required CI job. They use real sync, timeout
  and lock settings; none are weakened for speed.

## Seeded fixture for stdio-server tests

Classes that start the real MCP server against a qualified, indexed instance used to rebuild that instance in every
test (release copy, `initialize`, cohort qualify, index build: about 5 s of setup per test). `tests/support.py`
`seeded_instance(cls, build)` builds the instance once in `setUpClass` and gives each test its own writable copy
under its own temporary directory, removed after the test:

- the seed is never handed to a test; a test may change policy, manifest or documents, add a file, or unlink an index;
- a copy is complete (`copytree`, symlinks kept), so each test starts the server on its own root with its own audit log;
- inbox permissions the seed sealed read-only are restored in a class cleanup, and each copy's inbox in a test cleanup;
- no process, connection, mock or database handle is shared across tests.

Used by `tests/test_mcp_selection_boundary.py` and `tests.test_omission_lookup.McpOmissionTools`. Do not use it for
tests of the build, of crash recovery, or whose assertions depend on the build being unfinished: those keep building
their own instance.
