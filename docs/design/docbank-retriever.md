# Docbank Retriever backend (Kata ghvn)

Descriptive: change code and tests first, then this file. `registry.retriever("docbank", connection=..., root=...,
db=..., state=...)` searches and reads the exact docbank content versions the Librarian published with its index.
It uses the docbank HTTP API only: `POST /api/v1/search` (`granularity=section`, docbank#k50q), the explicit source
`fence` (docbank#t4e8), `POST /api/v1/text-citations/{outline,section}` (docbank#622q) and `GET /api/v1/coverage`.
It adds no docbank table, no metadata filter and no docbank-side selection. Documents the daemon cannot read are
served from the local index inside the same search ([local routing](docbank-local-routing.md)).

## The published snapshot

`tools/substrate/docbank_snapshot.py` derives the snapshot from the published index and `substrate_identity_map`
(`python -m tools.substrate.docbank_snapshot --root ROOT publish`, after `build` or `standing-publish`). It writes
`<index>.docbank-fence.json` atomically (private, checksummed, `signed_json`): the vault UUID, the index generation
(`published_at`, `manifest_hash`) and, per selected rendition, its receipt, artifact, docbank node and version,
source hash and index pin, and the `uncovered` paths. The confidence floors are derived from the documents at search time.

- Publication refuses (`snapshot-refused`, nothing written, the previous snapshot stays) when a selected rendition
  has no docbank binding of its original, a binding holds other bytes than the rendition was extracted from, a
  version ID is not a UUIDv4, or a version or path appears twice. A node contributes exactly one version, the one
  reviewed: when two selected renditions share a node (docbank refuses a fence with two versions of one node), the
  later receipt is fenced and the earlier one is `uncovered` (`details.uncovered_documents`, `uncovered_paths`;
  the publish command prints the same counts). A snapshot written before this change, with a `floors` key, still loads.
- A reader loads the snapshot with the index. A missing, altered or inconsistent file is `no-snapshot` /
  `snapshot-refused`, a snapshot of another index generation is `snapshot-refused`, and a different vault is
  `vault-mismatch` (docbank's `foreign_vault` refusal on the first request). Nothing falls back to an unfenced search.
- Snapshot reads follow [the published snapshot reads](published-snapshot-reads.md): a document added since
  publication is pending (`details.pending_documents`, `pending_paths`), never a reason to refuse; a replaced,
  withdrawn or changed document is document-stale: left out of search, `stale` on `get`, and its new version is
  not served until publication. A retained reviewed v1 is served after v2 arrives, and v2 only after publication.

## Search

The request floor (`confidence`: `include`, `last`, `exclude`) and `path` / `versions` narrow the version list
before ranking or limiting. A document is low confidence when its stored level, a recorded integrity audit, a
declared validity window or an open claim correction says so, and the fence is per version, so the whole document
moves with it (`last` sends the normal tier, then the low tier for the remaining slots; `exclude` counts what it
left out). One request carries the whole list. An empty set returns no hits and sends nothing; above 65,536
versions is `fence-capacity` (never truncated, sharded or widened). Every result is checked to lie in the fence
and the vault (`fence-leak`). `SearchHit.score` is docbank's raw `lexical_score` (BM25, higher ranks better; the
`score_direction` hook says so) or its `semantic_score`; `SearchResult.details` keeps `requested_mode`,
`actual_mode` (`mixed` when the requests of one search differ), `requests` (each fenced request's tier, modes,
degradations and coverage; [measured by](retrieval-parity-measurement.md)), `similarity_floor` (`min_similarity`, hybrid only), docbank's coverage and degradations, the snapshot
generation and the pending list. Hybrid mode replaces the_librarian#tk68; a daemon without embeddings refuses it.

A lexical request sends each query word in quotes (`index.fts_term`). Docbank widens an unquoted word to other forms
and to longer words that start with it, and those pushed exact matches down. Quoted, a word matches only itself, as in
the local lane. A hybrid request sends the text as typed, because the same text is embedded.

## Absence

`absence` uses the lexical lane only and refuses (`not-lexical`) any result whose `actual_mode` is not lexical.
When a term is missing it first checks `GET /api/v1/coverage` for the fenced versions in groups of 256 (the 4,096
coverage bound) and refuses `coverage-incomplete` unless every rendition is complete: no absence from a partial read.
One kind of unread version does not block: docbank's plan says `no_readable_text` when a source holds only tags,
comments or white space. The answer counts them in `documents_without_text`. Words inside such tags (an attribute
value) are therefore not seen. Locked, damaged, failed and not yet read versions still refuse.

## Reads

`get`, `get_many`, `resolve` and `outline` read the pinned version: docbank's `read_text_section` by `anchor_id`
with `expected_content_sha256` (exact anchor and hash, 404/409 fail closed), pages checked against their hash. The
Librarian keeps the claim-quote fallback, the typed `stale` (pinned source hash) and `superseded` packets, and the
read-time overlays (corrections, integrity and validity labels). A docbank packet is the pinned section's own text only: the local backend's inherited lead-ins and configured
context are not added (the packet caveat says so), and a preamble `line-N` fallback anchor is not readable
through `get` (docbank's section route answers 404 for it). An outline over 4,097 sections is refused
(`outline-capacity`), never returned in part. `absence` reports `sections_matching_any_is_lower_bound` when one
request (100 sections) could not list every match.

## Evidence

`tests/test_substrate_docbank_retriever.py`: the shared `RetrieverContract` against a scratch daemon, then the fence
(unreviewed v2, pending, replaced, withdrawn, trashed, wrong vault, empty scope, duplicate and missing bindings,
4,097 / 65,536 / 65,537 versions, hybrid and non-lexical refusals) and `tests/test_anchor_contract.py` (docbank's
outline against the grammar). Eval: `python -m tests.docbank_retriever_eval`; numbers are in the pull request.
The tests skip with a reason without a docbank binary built from a tree that has PR #27 and #28.
