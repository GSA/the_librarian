# Markdown preamble indexing (Kata a2kx)

Part of [section anchor resolution](section-anchor-resolution.md); follows Kata dhtr, which left a Markdown
preamble unindexed so `page-<n>` and `line-<n>` citations resolved to `missing`.

Text before the first heading of a Markdown document is indexed so those citations name the preamble's own text,
not the whole document and not the heading that follows.

- **Sections.** `context_index.preamble_nodes` builds one `preamble` section per citable span, using the
  grammar's own fallback anchors (`anchors.fallback_anchors`, the same output the shared golden fixture pins):
  every non-blank line before the first heading is cited `line-<n>`, or `page-<n>` when the retained
  rendition's envelope names the page, and all lines of one page form one `page-<n>` section. Blank lines
  have no anchor. A document with no text before its first heading, an empty one and a blank one add nothing.
- **Precedence.** A name another section already has (a heading titled `Line 1`, an `<a id="line-1">` entry)
  keeps its meaning; the preamble span of that name is not offered. An anchored entry or table row before the
  first heading keeps its own lines, which are not also a `line-<n>` section; the plain lines around it are.
- **Reads.** `get`, `get_many`, `resolve` and `10ee` pins treat a preamble section like any other: exact
  anchor or `claim-quote` tier, `stale` with a content hash or source-hash pin, `missing` for any other name.
  A preamble section has no parent, so `get` returns its own span (no document introduction repeated) plus
  the context rules attached to its document locator, and `outline` still lists headings only. The content hash is the SHA-256 of the span's text as for an entry;
  docbank defines no content hash for a fallback anchor, so it is not compared with docbank's.
- **Search.** A preamble section is indexed under its own text, so a hit carries the precise locator and
  `line_start`/`line_end` of the line or page that matched. The document node holds the same lead-in, so it
  yields: it is listed only for a query no single preamble section satisfies (terms spread over several
  lines), which keeps one passage from appearing under both. Ranking among the other documents and headings
  follows BM25 as before, over a slightly larger index; scores of shorter spans rise, so a preamble hit may now
  outrank a heading that matched the same terms more weakly.
- **Claim corrections.** A correction whose heading is gone follows its quote to the one preamble line or page that
  holds it and stays active (`relocated_to`); a claim split across lines is in no one section and reports
  `locator-missing`, never the document.
- **Index rebuild.** The index engine fingerprint covers `context_index.py`, so every deployed index reads as
  changed until `build` runs again. Nothing else migrates: existing heading anchors, aliases, content hashes
  and corrections are unchanged, and the stores are not touched.
- **Evidence.** `tests/test_preamble_index.py`; `tests/preamble_eval.py` is the synthetic before/after report
  (paged, headingless, empty, blank, heading-first and multi-heading documents), with the parent commit's run in
  `tests/preamble_eval_before.json` and this change's in `tests/preamble_eval_after.json`.
