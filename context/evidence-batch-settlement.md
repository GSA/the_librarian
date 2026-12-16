# Evidence batch settlement, supersession and preflight

How `python -m tools.intake.evidence ingest|qualify` decides what a batch run did, and when the Collector
cursor may move. Synthetic examples only. Background: [intake](intake.md#collector-structured-evidence-batches).

## Acknowledge only when settled

`counts.acknowledge` names the `collector changes ack` values only when every event is registered and
`qualify` left no work for a rerun. `counts.unsettled` lists why not (sorted), and `main` exits 1:

| Code | Cause |
| --- | --- |
| `transport-errors` | a review call failed (`counts.transport_errors`) |
| `selection-capacity` | the selection manifest was full, or a replacement was held for capacity |
| `publication-failed` | publication did not succeed (`counts.published` is 0), for example another cohort's selections still cite an older standing-policy version |
| `parts-deferred` | `--max-parts` left a rendition unreviewed |
| `not-in-receipts` | `--receipts` left an extracted entry unreviewed |

Fix the cause (retry, free room with `cohort deselect`, run without the narrowing) and rerun the same batch.
A replay changes nothing that is already settled.

## Revisions

- `correction_of` is followed back through the batch's own events to the newest registered ancestor of the
  same file role. A revision with no registered file (an unretained reference) in the middle does not break
  the chain: v1, v2 (unretained), v3 still retires v1.
- A revision that a qualified newer revision replaced reports `qualification: superseded` (code
  `superseded-in-batch`). It is not counted `qualified` and writes no omission row, on the first run and on
  replays and overlapping windows.
- A revision that does not qualify never writes an omission row for a path an older selected revision (or
  another qualified revision of the same path) still serves, so the omission lookup does not answer a false
  `not-indexed`.
- An older revision is never reviewed or selected once a newer revision of its record is selected: replaying
  only an older window (or qualifying a revision that was only ingested) after the newer one qualified marks
  it `superseded` before review, and a batch revision that is selected while a selected newer one exists is
  retired. The ledger's correction chain is the evidence.

## Origin kind

The version 3 sidecar always says `declared-remote`. A batch event whose `origin.kind` is `local-path` or
`operator-supplied` refuses the whole batch with `batch_origin_unsupported` before any write. Locators are
recorded exactly as the manifest gives them (`#` and spaces are not re-encoded); the upload rules still
bound their length and characters.

## Preflight in `load`

Before any write `load` also checks the types of `changed_fields`, `changed_sections`, `origin.instance`,
`producer.product`; a non-empty `upstream_version` and `attachment_id`; builds every planned upload
descriptor with the same validation the upload path applies (text length and control-character limits,
upload name); and reads every planned file as strict UTF-8 text within the upload size limit. Refusals keep
the upload code (`invalid_origin`, `invalid_request`, `type_mismatch`, `input_budget`) or `invalid_batch`.
A long or unusual filename is made a valid upload name rather than refused.

## Before/after eval

`python3 tools/diagnostics/evidence_batch_eval.py --tree CHECKOUT [--metrics ...]` builds synthetic
multi-revision batches in temporary instances, uses a fake reviewer and prints aggregate counts only: false
`not-indexed` answers, qualified-count accuracy, acknowledge cursors on unsettled runs, origins labelled
`declared-remote` for a `local-path` event, records left with several revisions selected after an older revision follows a selected newer one, and partial writes on malformed batches. Run it on an
`origin/main` worktree and on the branch to compare; results belong in the Kata and the PR.

Tests: `tests/test_intake_evidence_followup.py` (`OmissionRowTests`, `SupersessionTests`, `AcknowledgeTests`,
`OriginTests`, `LineageTests`, `PreflightTests`, `OlderRevisionAfterNewerTests`, `EvalTests`).
