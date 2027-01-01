# Hybrid search: BM25 plus passage embeddings (Kata bdq2)

Optional. With no `config/embedding.local.json` nothing changes: `search` is the literal FTS5 BM25 search, and no
vector store exists. Hybrid search is a second ranking lane that fuses BM25 with embedding similarity so a
plain-language question can find text that shares no word with it. It is discovery only, like every search hit.

## What is embedded (the scope decision)

The live index holds 6,949,686 sections of which 6,882,351 are `extraction-record` rows (one per line or element)
and 67,331 are `rendition-heading` rows (counts from the 2027-01-01 read-only check in the Kata). One vector per
section would be 10.7 GB at 384 dimensions in float32 (21 GB at 768), before index overhead. **Every section is not
embedded.**

**Unit: the passage** (`tools/hybrid/passages.py`). A passage is consecutive extraction records of one document,
starting a new passage at each Markdown heading and whenever `max_chars` (default 4000) would be exceeded. Its
embedded text is the covering heading title plus the records' search text. A document with no extraction records
contributes one passage per section. A passage is named by its first record's locator, so `get` reads it, and is keyed
by the SHA-256 of the exact embedded text.

**Scope: normal-confidence documents first** (`scope: "normal"`, the default; `"all"` adds low-confidence
documents). On the live index that is 15,212 of 27,496 documents (55.3%). A low-confidence document is still found
by the lexical lane and, when hybrid fusion returns it through BM25, is marked as before.

**Vector size: int8** (`dtype: "int8"`, default), 1 byte per dimension, against 4 for `float32`. Vectors are
unit-normalized and quantized to `round(x * 127)`; the dot product divided by 127 is the cosine, so the similarity
floor has the same meaning in both dtypes. The dtype is part of the fingerprint.

Sizes, at 384 dimensions, for the options compared (vector bytes only; the store adds about 72 bytes per distinct
vector and 320 per passage, measured on synthetic data: 513 bytes per 384-dimension int8 row including SQLite overhead
for a synthetic 50,000-row store):

| Unit and scope | Vectors | float32 | int8 |
| --- | --- | --- | --- |
| Every section (rejected) | 6,949,686 | 10.67 GB | 2.67 GB |
| Heading sections only | 67,331 | 0.10 GB | 0.03 GB |
| Passages, 10 records per passage (assumed), all documents | about 0.69 M | 1.06 GB | 0.26 GB |
| Passages, 10 records per passage (assumed), normal documents (55.3%) | about 0.38 M | 0.58 GB | 0.15 GB |
| Passages, 20 records per passage (assumed), normal documents | about 0.19 M | 0.29 GB | 0.07 GB |

The records-per-passage ratios are assumptions: no live text was read. **The owner measures the real number with
`python -m tools.hybrid plan` on the instance** (read-only, embeds nothing, reports vectors, store bytes and
embedding calls for a scope, and `--scope`, `--max-chars` and `--dimension` compare alternatives). Embedding the live
instance is a separate owner decision. A brute-force scan costs about 0.4 s per 100,000 int8 vectors at 384
dimensions in pure Python (measured on synthetic data); a store much above half a million vectors wants an
approximate index or a coarser unit, which this change does not add.

Cheaper choices that were rejected: headings only (67,331 vectors, but a heading section's text is cut at 24,000
characters and dilutes a paraphrase's meaning), and every record (the 10.7 GB figure).

## Providers and the fingerprint

`config/embedding.local.json` (ignored; `config/embedding.example.json` shows the shape), schema
`embedding-config-v1`. The `provider.kind` is one of:

- `local-hash`: deterministic hashed words and trigrams. Offline, no dependency, no semantic generalization; for
  air-gapped smoke runs and CI.
- `command`: a local program you supply. It reads `{"texts": [...]}` on stdin and writes `{"vectors": [[...]]}` to
  stdout, so any offline model works and the toolkit adds no model or large dependency.
- `openai-compatible`: `POST <baseUrl>/embeddings` on a provider of a Pi `models.json` (the USAi endpoint).
  Redirects are refused, 429 and 5xx retry with backoff, and the `concurrency` cap uses the intake limiter
  (`tools/intake/throttle.Limiter`), which halves on 429 or 503.

The `embedding_fingerprint` is the SHA-256 of `{kind, model, dimension, normalization: l2, dtype}`. The similarity
floor, default mode and scope are query-time settings and are not part of it.

## Derived store and incremental publication

`<index>.vectors.sqlite3` (beside `<index>.sqlite3`) is derived and rebuildable; deleting it loses only embeddings.
It holds, per document, the source hash and unit it was planned under, its passages, and vectors keyed by
`(fingerprint, text hash)`. Publishing an index never touches it, and it is never an authority store.

`python -m tools.hybrid embed` syncs it: a document whose source hash and unit match the store is skipped without
reading its sections (0 embedding calls for an unchanged publication); a changed document is re-planned and only
texts without a vector are embedded; a deselected document is removed; an identical text anywhere costs one vector.
`--max-calls N` stops before more than `N` embedding calls and reports `stopped: call-limit`. Switching model or
dimension changes the fingerprint: vectors of the old one stay until the new sync completes, `status` reports
them as `stale_vectors`, hybrid search is refused meanwhile, and lexical search, catalog receipts and standing
reviews are unaffected.

## Search behavior

`search --mode lexical|hybrid` (MCP `search` `mode`); the default is `lexical` unless the instance's
`default_mode` is `hybrid`. Hybrid fuses the lexical top 50 and the semantic top 50 passages by Reciprocal Rank
Fusion, `1 / (60 + rank)` per list, ties broken by best rank, list order, then locator. A lexical hit is keyed by the passage holding its first line, so a passage found by both lanes is one
candidate. The result carries `requested_mode`, `actual_mode`, and a `hybrid` block (similarity floor, fusion,
fingerprint, candidate counts); each hit carries `retrieval` (`lexical_rank`, `semantic_rank`, `similarity`, `rrf`).
`OnePerDocument` then collapses an unscoped search exactly as for lexical results.

Boundaries hold for the semantic lane before its candidate limit: the published selection, snapshot staleness, `path`
scope, `as_of` validity, integrity flags, open corrections and contradictions and `low_confidence`
(`include | last | exclude`). No passage below `min_similarity` (default 0.3) is a candidate. Lexical hits keep the
lexical lane's own filtering. A passage only the semantic lane found is labelled by the same rules as a lexical hit; its excerpt is the passage's text and, when it spans several records, `passage` names the first and last record locators (read them with `get-many`).

A hybrid request is **never silently downgraded**: with no configuration, missing or partial vectors, a fingerprint
mismatch or a failing provider, `search` exits non-zero with code `hybrid-unavailable` naming what is missing.
`absence` stays lexical-only whatever the mode; an empty hybrid result still carries the lexical absence report.
`status` gains a `hybrid` block (readiness, fingerprint, embedded and pending document and passage counts, stale
vectors) only when an embedding config exists.

Ranking order is not changed by this capability: the lexical lane's order, and any rule Kata cmdj adds for current
editions, apply to the lexical candidates as before. When cmdj merges, its rule for hybrid results is a separate
change.

## Evidence

`tests/test_hybrid_search.py` (RRF ordering and ties, similarity floor, `low_confidence` modes before the limit,
path scope, deselected documents never served, incremental reuse with 0 calls, model-switch invalidation, refusals,
lexical-only absence, the dry-run plan) and `tests/test_hybrid_cli.py` (the commands end to end). Everything runs
offline with a concept-table embedder (`tests/hybrid_fixture.py`), standing in for a model.
`python -m tests.hybrid_search_eval` prints the before/after report on a synthetic corpus, including a plain-language
question about sending data to an outside agency: paraphrase hit@1 0.0 (lexical) to 1.0 (hybrid), keyword MRR
unchanged, 0 absence queries with hits, 0 absence classifications changed, 0 hits from an unselected document.
`python -m tools.evals run --mode hybrid` scores an instance's own cases in hybrid mode. The eval shows the fusion
and the boundaries, not a real model's quality; a read-only instance eval was not run.
