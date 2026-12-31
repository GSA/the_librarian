# One hit per document in search (Kata qbft)

Several sections of one document often fill the top ten of a search and push other relevant documents out. An
unscoped `search` now returns each document's best-ranked section once. The other matching sections stay readable.

- **Rule.** `tools/substrate/one_per_document.py` (`OnePerDocument`) wraps the configured Retriever (local or docbank)
  in the `search` command and in `tools.evals`. It ranks a window of 50 sections, keeps the first (best) section of
  each document in rank order and returns `limit` documents at most. The ranking, scores, filters, confidence floor,
  `excluded`, `filtered` and absence report are the section search's; `confidence` describes the hits returned. The
  choice is made after ranking, outside `context_index.py`, so the engine fingerprint is unchanged and no index is
  rebuilt.
- **`more_in_document`.** A hit whose document matches in other sections carries `more_in_document: N`, the number
  of other matching sections, so a caller knows a read of the document may find more. It is capped by the 50-section
  window: 49 means 49 or more. It is absent when nothing else in the document matches. Every other hit field is
  unchanged (the field is additive; no MCP or CLI field was renamed or removed). Costs one extra section search per
  returned document.
- **`path=` scoped search.** Unchanged: every matching section of that document, no `more_in_document`. This is how
  to read the other sections. `get` of a locator is unchanged.
- **Absence and refusals.** Unchanged. A search with no match reports the same absence classification; a bad
  `limit`, `path`, version pin or confidence mode is refused as before. Window effect: a handful of documents that
  fill all 50 ranked sections can leave fewer than `limit` documents (in a live 261-case check, 4 of 261 queries
  had under ten documents among 50 sections).
- **Not changed.** `find-conflicts` calls the section search (its candidates are sentences, and it needs every
  matching section). The docbank backend's merge of its local documents keeps sections; the collapse applies to the
  merged list.
- **Evidence.** `tests/test_one_hit_per_document.py` (CLI behaviour, the count, scoped search, limit, absence,
  confidence summary, parallel scores). Before/after: `tests/one_hit_per_document_eval.py`, synthetic, rates and
  counts only (`python -m tests.one_hit_per_document_eval`).
