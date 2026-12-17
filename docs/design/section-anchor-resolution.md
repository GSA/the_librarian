# Section anchors and citation resolution (Kata dhtr)

Part of the substrate ports described in [current-state.md](current-state.md); see also the
[Retriever port](retriever-port.md).

A citation is `<rendition_path>#<anchor>`. docbank owns the anchor grammar
(`docbank-section-anchor/v1`, docbank `docs/architecture/section-anchors.md`); the Librarian conforms to it, so a
saved locator, a `10ee` version pin or a `review_events` claim correction names the same section whichever
backend serves it, and a backend swap or re-chunking does not strand it.

- **Grammar.** `tools/context_index/anchors.py` implements it for the local backend. A Markdown heading's anchor
  is the slug path of its headings, joined by `/` (`guide/setup/notes`); a repeated sibling slug gets `-2`, `-3`
  (suffixes are per parent). A leaf alias (the last slug alone) is offered when exactly one section ends in it
  and no section has it as its full anchor. Text before the first heading is cited `page-<n>` (paged
  renditions whose envelope names the page) or `line-<n>`. `content_sha256`, line spans and the heading path
  are verification metadata, not identity. `context_index.parse_document` builds its sections from this module.
- **No migration, and no silent redirect.** The flat slugs earlier indexes gave headings (`notes`, `notes-1`,
  `setup-1`, numbered over the whole document) stay citable as aliases, but never take a name from a section's
  grammar anchor: the anchor an index returns is always exact. Where a saved flat name is also another section's
  anchor (three equal top-level `Notes`: the old `notes-2` was the third, the anchor `notes-2` is the second),
  the name is ambiguous. `resolve` returns `missing` with `reason: ambiguous-anchor` and each candidate's
  locator and content hash; a pinned `expected_content_sha256` or a `claim` that selects exactly one resolves it.
  `get`, `get_many` and `10ee` pins refuse it (even with an unchanged source hash), and a stored correction on
  it follows its quote. Nested leaf aliases that a flat slug already names are not offered.
- **Shared fixture.** `tests/docbank_anchor_golden/` mirrors the synthetic golden fixture docbank commits at
  `document/testdata/anchors/golden-v1/` (docbank#sdts). It is imported by pinned docbank commit
  (`PINNED_COMMIT` in `tests/docbank_anchor_fixture.py`), never edited: `python -m tests.docbank_anchor_fixture
  sync <docbank checkout>` rewrites it from the pin and records each file's SHA-256 in `MANIFEST.json`;
  `tests/test_anchor_contract.py` fails on a hand edit; `python -m tests.docbank_anchor_fixture verify <docbank
  checkout>` compares the mirror with the pinned commit of a real clone, and the test suite runs the same
  comparison against a synthetic git repository (CI has no docbank clone). The shared `AnchorContract` checks
  that the local grammar gives every anchor, alias, heading path, content
  hash, line span and `page-<n>` / `line-<n>` fallback the fixture lists. The docbank-backend case is the one
  skip, listed in `.github/expected-skips.txt` until that backend exists (Kata ezpw); docbank pins the same fixture with its own
  `TestSectionAnchorGoldenV1`.
- **Fallback anchors.** `page-<n>` and `line-<n>` for text before the first heading are quotation-placement
  anchors in docbank: they have no section or content hash. `anchors.describe` produces them and the fixture
  pins them, but the local Markdown index does not build sections for them, so `resolve` of such a locator on a
  Markdown preamble is `missing` (fail closed). Rendition line records already carry `line-<n>` sections.
  Indexing preamble spans is the separate Kata a2kx, because it adds sections to search. A quote that only the
  preamble holds is not a section either, so the claim-quote fallback never resolves to the document node.
- **Resolve port call.** `Retriever.resolve(locator, expected_content_sha256=None, claim=None)` returns a
  body-free result: `status` (`resolved`, `stale`, `missing`, `superseded`), `tier`, `resolved_locator`,
  `resolved_anchor`, and `content_sha256` (or `current_content_sha256` when stale), hashed as the grammar hashes a section (a docbank
  envelope is not part of a document's hash). The local backend
  (`tools/context_index/resolution.py`) does exact anchor or alias, and, when the anchor is gone and the caller
  gave a quote, the claim-quote fallback: the one section of the same document whose own text holds the
  whitespace-collapsed quote (tier `claim-quote`; a quote in several sections or none stays `missing`). It
  never returns a neighbouring section or the whole document for a specific anchor. A docbank backend maps
  docbank's exact anchor and content-hash check (docbank#622q) onto the same statuses and uses the same
  quote fallback.
- **Callers.** `get`, `get_many` and `10ee` pins decide through `resolve`: a resolved anchor reads as before, a
  superseded receipt returns its replacement, an anchor the changed document no longer has returns the typed
  `stale` packet when pinned and refuses otherwise (the roborev 1180 fail-closed guarantee). Backend chunk
  identifiers never appear in a `locator` field.
- **Claim corrections.** When a correction's locator no longer resolves but exactly one section of the same
  document still holds the quoted claim, the correction follows it there and stays active: its entry shows
  `relocated_to` and, only when the source changed, `drift: source-changed`. A claim in several sections, or in
  none, keeps the existing drift states (`locator-missing`, `locator-and-claim-missing`, `claim-not-found`).
  `corrections.sql` and the stored target are unchanged: no fingerprint columns. A stored locator that is a
  flat alias still finds its section.
- **Not here.** SimHash and Jaccard similarity matching was dropped from the plan: docbank resolves the exact
  anchor plus content hash, and the Librarian adds only the exact quote fallback.
- **Evidence.** `tests/test_anchor_contract.py` (fixture, flat aliases), `tests/substrate_contract.py`
  `RetrieverContract` resolve cases run by `tests/test_substrate_local_retriever.py` (exact, alias, missing,
  stale, quote, malformed hash, unselected document, returned locators), `tests/test_corrections.py` (a renamed
  heading stays active; a claim in several sections is not guessed; a changed claim still drifts).
  `tests/retriever_eval_golden.json` and `tests/identity_map_eval_golden.json` were regenerated: the only
  differences are nested sections now listed under their full anchor.
- **Block rules and content hashes.** `anchors.scan_lines` follows the pinned Goldmark parser for GFM tables (a
  `---` after a table is a thematic break, a table body row starting with `#` is not a heading), leading link
  reference definitions (never Setext text), pipe-less tables, and headings after a list item with a blank line
  (below the item's content indent they leave the list). `tests/docbank_anchor_cases/` holds 36 synthetic inputs and
  the sections docbank's grammar finds at the pinned commit (`anchorprobe.go.txt` is the derivation; it is
  the same steps as docbank's golden test); `tests/test_anchor_resolution.py` compares anchors, hashes and line
  spans for each. A heading section's content hash is the grammar's, so a standalone `<a id>` line before a
  heading, which the index files with the previous section, does not change it.
- **Quote fallback.** A section's own text excludes its subsections wherever they sit, so a quote in an anchored
  table row or a child is the child's, and own text after an anchored row still belongs to its section. A
  rendition's one-line records and its heading spans overlap: a one-line claim resolves to its record, a claim
  across lines to the one span, and two records or spans are never chosen between.
