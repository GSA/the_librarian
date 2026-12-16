# Snapshot reads

Readers (`search`, `get`, `get-many`, `outline`, `find-conflicts`, `check-answer`, `evidence-*`,
`match-cards`, claim corrections, `status`) serve the last published index as a consistent snapshot.
A change since publication is classified instead of refusing every read.

| Class | What changed | Reader behavior |
|---|---|---|
| pending | a document the manifest selects that the index does not hold | served snapshot; responses carry `pending_documents` and up to 20 `pending_paths` |
| document-stale | a published document whose source changed or is missing, whose selection entry, catalog pins or cited review events changed, or that a newer catalog version supersedes | `get`/`get-many` return `status: "stale"` (no text) for that document, search leaves it out and lists it under `stale_paths`, `evidence-check` reports `stale`, cards citing it are stale; every other document stays readable |
| index-stale | engine fingerprint, schema, audience, policy or corpus metadata changed, a published document is no longer selected, the context rules changed, or a table is missing | every read refuses with the reasons, as before |

Every response also carries `index_published_at`. `status` additionally reports `stale_documents` and
`stale_paths`, and `fresh` is true while only pending or document-stale differences exist.

Publication (`build`, `standing-publish`) and `tools/evals` keep the strict check
(`context_index.freshness`): a pending or changed document is still a refusal there, so a published index
and a scorecard are never built on a mixed state.

`qualify` publishes at the end of a run and after every `--publish-every` newly qualified selections
(default 500; 0 for the end only); `--no-publish` leaves it to `cohort publish`. Pending documents clear within
one publication cycle with no manual `build`. An interim publication that fails does not stop the run.

Implementation: `tools/context_index/snapshot.py` (`assess`), the index records the selection it was built
from (`published_selection`), a per-document pin (`document_pins`) and `published_at` in its metadata.
Tests: `tests/test_published_snapshot.py`, `tests/test_intake_cohort.py::AutoPublishTests`. The
before/after measurement is `tools/diagnostics/snapshot_eval.py`.
