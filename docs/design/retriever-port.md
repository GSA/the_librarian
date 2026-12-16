# Retriever port and the local backend (Kata qmpw)

Part of the substrate ports described in [current-state.md](current-state.md).

- **Port.** `Retriever` (`tools/substrate/ports.py`) has `lanes`, `search`, `absence`, `get`, `outline`, `resolve` (see
  [section anchors](section-anchor-resolution.md)) and `get_many`.
  `search(query, limit=, filters=)` returns a `SearchResult` (`values.py`): section-level `SearchHit`s (locator,
  `version_id` = the document's source SHA-256, raw `score`, the `lane` and `mode` actually used (each lane declares its own score direction; the contract takes a `score_direction` hook, and local bm25 is `lower`), excerpt and the
  backend's full discovery `record`), the result's lane and mode, the confidence block, the count of passages
  `exclude` left out and a `filtered` note when exclusion emptied the result. Scores are the lane's own raw
  values and are never normalized across lanes: the local lane reports FTS5 `bm25` (lower ranks better).
- **Filters apply before `LIMIT`.** `filters` accepts `path` (one selected document), `versions` (a list of
  source SHA-256 hashes; only those versions' sections can rank) and `confidence` (`include`, `last`, `exclude`).
  The SQL in `context_index.lexical_search` applies all three in the `WHERE`/`ORDER BY`, so a filtered-out
  section never uses up a result slot. An unknown filter, a malformed version pin or an invalid mode raises
  `RetrieverFailure` (code `unknown-filter` or `refused`).
- **Absence is a separate, lexical-only operation.** `absence(query, filters=)` returns the existing
  classification (`absent-corpus`, `absent-partial`, `present-uncombined`) with `lane: "lexical"`, over the same
  `path`/`versions` scope as `search` (`scope` is `selection`, `path` or `versions`). Empty search results stay
  empty and the `search` command attaches this report only when exclusion did not cause the emptiness; a
  semantic or hybrid lane (Kata tk68) may add ranking lanes but must not answer `absence`. Absence reports what is
  indexed, never that a fact does not exist.
- **Local backend.** `tools/substrate/local_retriever.py` (`LocalRetriever`, name `local`, one `lexical` lane)
  wraps the existing code without changing it: `search` calls `context_index.lexical_search` (the former body of
  `search`, now returning hits with raw scores and source hashes), `absence` calls `classify_absence`, and `get` /
  `get_many` call `packets.packet` / `packets.packet_many` (`get` also takes the rv07 `offset` page, and `outline` calls `packets.outline`; `get` and `get_many` refuse an unknown `format` with `RetrieverFailure`) (budgets, qualification context, confidence,
  corrections, and the typed `stale` and `superseded` statuses are unchanged). It is bound to one read-only
  index connection, the instance root and the selection config (`registry.retriever("local", connection=...,
  root=..., config=...)`). The index's `IndexError_` becomes `RetrieverFailure` (code `refused`) with the same
  message and the original as `__cause__`.
- **Callers.** `python -m tools.context_index.context_index` `search`, `get` and `get-many` (and so the MCP server,
  which runs it) reach the backend through the port. `context_index.search` keeps its signature and JSON result and
  is itself built on the port, so `find-conflicts` and `tools.evals` see the same envelope. Arguments, output,
  exit codes and error text are unchanged.
- **Evidence.** Contract: `tests/substrate_contract.py::RetrieverContract`, run against the local backend by
  `tests/test_substrate_local_retriever.py::LocalRetrieverContract` (lane/mode reported, rank order, limit,
  path and version filters before the limit, malformed pins, low-confidence modes and `exclude` before the limit,
  the `low-confidence-excluded` result, lexical-only absence and its scope, version-pinned `get`/`get_many`,
  superseded receipts, coded refusals). No-behavior-change eval: `tests/test_retriever_eval.py` compares
  `python -m tests.retriever_eval` (synthetic corpus, 14 searches including absence, exclusion and an open claim
  correction, plus the `tools.evals` scorecard aggregates and per-case outcomes) with
  `tests/retriever_eval_golden.json`, which was recorded on the commit before the port.
