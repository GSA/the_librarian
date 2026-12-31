# Docbank local routing (Kata 3yvr)

Descriptive: change code and tests first, then this file. Audience: operators and coding agents running the `docbank`
Retriever. Formats a docbank daemon cannot read stay in the Librarian's own index and are searched inside the same
request as the docbank fence.

## Why

Searching two docbank profiles does not close the gap: no daemon profile reads `text/html` (Trafilatura is a library
no profile uses), images need an extra service (Docling Serve or an image reader), semantic scores from different
profiles cannot be compared, and a second profile doubles the requests. So those documents stay `local`.

## Marking at snapshot time

`docbank_snapshot.publish` reads the daemon's `format-coverage/v1` (`GET /api/v1/formats/capabilities`) and
`tools/substrate/docbank_routing.route` marks each selected rendition from its original's file name:

| Original | Backend |
| --- | --- |
| image (`png`, `jpg`, `jpeg`, `gif`, `webp`, `tif`, `tiff`, `bmp`), HTML (`html`, `htm`, `xhtml`) | `local`, always |
| a format whose `text` capability the daemon reports `qualified`, or one docbank's plain-text reader serves (`txt`, `md`, `json`, `csv`, `yaml`, `xml`, `rst`, `tex`, source code) | `docbank` |
| any other format (`unsupported`, `unqualified`, or an extension the daemon does not list) | `local` |
| a MIME archive saved as `.doc` (rendition format `mhtml`) | `docbank` |

A daemon without the coverage endpoint routes only images and HTML to `local`. A `local` document needs no docbank
binding and is never fenced; it is listed under `local` (`path`, `receipt_id`, `kind`, `level`) in the signed
snapshot file. A snapshot written before this change has no `local` key and loads as all `docbank`.
`status` reports `retrieval_backends` (`docbank`, `local`, and `local_formats` counts per kind) when the instance runs
the docbank Retriever. Counts only, no path.

## Unread documents

Docbank can refuse one file of a format it reads (locked, damaged, no text, an external resource) or not have reached it
yet. The Librarian already holds its own text of every selected document, so publication marks such a document `local`
with the kind `docbank-unread` and its `version_id`. It stays searchable, and a later publication fences it once
docbank has read it. `read_by` (`profile`, `fingerprint`) records which profile read the fenced versions.

`GET /api/v1/coverage` counts read versions but does not name the others, so a mixed group of 256 is halved until each
part is all read or all unread. A version fenced by the previous snapshot under the same vault and profile is not asked
about again, and versions that were unread last time are asked about together. The first publication under a profile is
therefore slow when many versions are unread; later ones cost a few requests. Without a configured profile nothing is
marked, and absence refuses.

A version docbank withdrew (trashed) reports `stale` in the same counts, and is neither fenced nor served locally, even
when it was trashed before its first publication. The halving separates withdrawn, read and unread versions in a mixed
group; `WithdrawnEvidence` covers a mixed batch across a chunk boundary and a republish.

## Search

With no `local` document a search is unchanged. Otherwise `DocbankRetriever.search` sends the fence without the
`local` documents, searches the local FTS index for only those paths (`tools/substrate/docbank_local.py`, through the
same temporary exclusion table a snapshot reader uses for stale documents, so no index schema or engine code
changes), and merges the two ranked lists by reciprocal rank fusion (`1 / (60 + rank)`; docbank's list wins a tie).
Raw scores are never compared: a docbank `lexical_score` and an FTS5 `bm25` come from different indexes. The merged
`SearchHit.score` is the fused value (higher ranks better); each hit's `record.backend` says who found it and keeps
the raw value (`record.docbank.lexical_score`, `record.local.bm25`). `confidence=last` keeps low confidence after
normal across both lists; `exclude` counts what either side left out.

`details.requests` keeps the docbank requests. `details.fusion` is `reciprocal-rank` and `details.backends` gives
`documents` and `hits` per backend, the local `formats`, and each backend's lane. A `local` document answers the
lexical lane only: a hybrid request still sends hybrid to docbank, and the local list is lexical.

## Absence

A term is absent only when both backends say so: docbank's lexical lane over the fence, with its profile check, and
the local index over the `local` documents. The profile check runs only when both sides
miss a term. A `path` filter names one document, so
only that document's side is asked.

## Reads

`get`, `get_many`, `resolve` and `outline` of a `local` document use the local reader and its packets; every other
document is read from docbank as before.

## Evidence

`tests/test_substrate_docbank_routing.py` (marking and fusion, no daemon) and the `LocalRouting` and `StatusCounts`
cases in `tests/test_substrate_docbank_retriever.py` (a local-only format is found, the merged ranking is stable,
absence needs both sides, a `local` document is never fenced). The daemon cases skip with a reason without a docbank
binary.
