# Docbank parity gate and backend choice (Kata 8v3h)

Descriptive: change code and tests first, then this file. How an instance moves from the local substrate backends to
the docbank ones: one offline gate that compares both backends from the same catalog, then one setting.

## The choice is one file

`config/substrate.local.json` (ignored, per instance) holds `{"backend": "local" | "docbank"}` and, only with
`docbank`, at most one `local_capabilities` entry naming a port (`backup`, `document_store`, `extractor`,
`retriever`) that stays `local`: the single per-capability exception. No file means every port is `local`, so nothing
changes until an owner writes it. `registry.configured(port, root)` answers the backend name; anything malformed is a
`ValueError`, never a guess. `tools.context_index.cli` (`search`, `get`, `get-many`, `outline`),
`tools.context_index.integrity audit`, `tools.backups` and `tools.instance_backup` read it. Flipping is that one edit;
removing the file is the rollback. The docbank connection settings stay in `config/docbank.local.json`
([DocumentStore](docbank-document-store.md)).

Intake (`submit-file`, drop scan, cohort) still registers a catalog receipt locally and ingests through the one path
drop -> `FileIntake` -> `DocumentStore.put` -> identity-map bind; the extractor `local` backend also stays the one that
prepares and registers renditions in the catalog (`registry.local_extraction`). The setting chooses what serves reads,
integrity and backups.

## The gate

`python -m tools.substrate.parity --root ROOT --cases CASES [--citations FILE] [--backup PREFIX]` is read-only and
prints one numbers-only report (`librarian-parity/1`; no path, locator, hash, query or passage). It needs the
instance's published index, a docbank vault holding the replayed originals bound in `substrate_identity_map`
(Kata 0ga7 rebind: `(source_sha256, origin_key, rendition_sha256)`), and the docbank fence snapshot
(`python -m tools.substrate.docbank_snapshot publish`). A check that cannot finish is a failed check: an outage, an integrity failure or a probe search the backend refuses
fails its check, and only a refusal to resolve a citation counts as failing closed. Text is compared in any script, and a
claim with nothing left after normalization proves nothing. A claimless citation passes only when docbank's section
has the same content hash as the local one.

| Check | Passes when |
| --- | --- |
| `identity` | every selected rendition's original is bound with the pinned hash, the audit has 0 hash mismatches, 0 selection members are unbound, and the fence snapshot derives |
| `anchors` | every correction target and `--citations` pin resolves on docbank to text that holds its claim, or fails closed; 0 wrong binds; tier counts are reported for both backends |
| `corrections` | the open corrections that resolve locally still resolve (none would become `locator-missing`) |
| `retrieval` | `tools.evals` cases on both backends: docbank MRR, hit@k, recall@k and absence accuracy within the stated tolerances of local (`parity.TOLERANCE`, overridable with `--tolerance`), 0 leakage, 0 hits below the floor, no errors, p95 inside the budget |
| `extraction` | every format the local extractor can run here is claimed by docbank, and a seeded sample of retained originals reads to equal normalized text and equal confidence reasons. The sample reads the rendition docbank already published (`DocbankExtractor.published`); it never starts processing, so an unprocessed original fails the check |
| `backup` | the split backup named by `--backup` verifies and its vault part reads back with 0 problems (the [r40f drill](docbank-backup-split.md)) |

Locator expectations are compared by document, because local anchors are line records and docbank's are heading
sections.

`decision` is `flip`, `flip-except:<port>` (every failing check belongs to one port: keep that port `local` in the
file and flip the rest) or `hold`. The exit status is 0 unless `hold`.

## Evidence

`tests/test_parity.py` and the committed synthetic eval `python -m tests.parity_eval`: a healthy instance, then one
injected fault per scenario (altered bank bytes, a citation that resolves to another section, a search that finds
nothing, a hit from an unselected document, other extracted text, other confidence reasons), each holding the flip on
its own check. Instance numbers are recorded in the pull request and the Kata only.

## Not in the gate

Replaying the originals into a fresh vault, the one-release rollback and deleting the local substrate code are
operations on an instance, not code in this repository. The local code stays until the owner has run the gate on the
instance and the rollback release has passed.
