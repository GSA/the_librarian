# Retrieval parity measurement and cited passages (Kata batn)

Descriptive: change code and tests first, then this file. An offline, read-only evidence report that extends the
[parity gate](docbank-parity-gate.md) without changing it. It adds no production mode or default, adopts nothing and
weakens no integrity check. The gate's `retrieval` check, its document-level scoring and `librarian-parity/1` are
unchanged; this report is `librarian-retrieval-parity/1`.

```sh
python -m tools.substrate.retrieval_compare --root ROOT --cases CASES \
    [--passages FILE] [--hybrid [--min-similarity X]] [--passes N] \
    [--keyword-budget-ms 250 [--enforce-keyword-budget]] [--tolerance METRIC=VALUE] [--out FILE]
```

It needs what the gate needs: the published index, the docbank vault bound in the identity map and the fence
snapshot. The cases are the same `tools.evals` file. One run scores **one published selection** (both backends share
the open index and snapshot; a changed index refuses). Exit 0 only when every requested tier and the passages pass;
1 for a failed or unproven report; 2 for a refused input. The report holds counts, rates and milliseconds, never a
path, locator, hash, query, claim or passage.

## Tiers and the mode actually used

`local-lexical` and `docbank-lexical` always; `docbank-hybrid` only with `--hybrid` (the default search path stays
lexical). `DocbankRetriever` now records, per fenced request, the requested and actual mode, degradations and
coverage in `SearchResult.details["requests"]`; a search whose requests ran in different modes reports
`actual_mode` `mixed`. Each request is then classified (`retrieval_observe.mode_status`):

| Status | Meaning |
| --- | --- |
| `verified` | every request ran in the mode asked for, with no degradation; for hybrid also `coverage.state` complete with every scoped document complete |
| `fallback` | docbank answered in another mode (for example keyword search for a hybrid request) |
| `mixed` | requests of one search (confidence tiers) ran in different modes |
| `degraded` | docbank named a degradation, such as `semantic_index_building` |
| `incomplete` | hybrid coverage was not complete |
| `failed` | the request raised (a refused hybrid on a daemon without embeddings is this) |
| `no-request` | the fence was empty, so docbank saw nothing; counts for lexical, never for hybrid |

A tier is `verified` only when every request of every `--passes` pass and every probe was, and its status is `fail` otherwise even when
its ranking numbers are within tolerance (`metrics_within_tolerance` reports what the numbers alone say). Counts per
status, backend `failure_codes` and degradations are in each tier; `failures` lists why the tier did not pass
(a ranking metric, `confidence-mismatch` when a case's required confidence label was wrong, `mode-not-verified`).

## What is scored

- **Cases and denominators.** `denominators` are the runner's: known-item, absence and other cases of the file
  (the instance's current file: 274 = 261 known, 12 absence, 1 other), and each tier restates its scored counts,
  `errors`, `hit_at_10`, `recall_at_10` and `mrr` at cutoff 10, with the existing tolerances
  (`parity.TOLERANCE`; docbank may be at most 0.01 below local on recall and hit, 0.02 on MRR, and not below on
  absence). Locator expectations are reduced to their documents, as in the gate. Confidence, `must_not`, leakage
  (a hit outside the selected, current index) and below-floor hits (an `exclude` search that returns a low-confidence
  hit) are checked on every tier; an unrunnable probe is counted, never read as no hits.
- **Absence** is classified by the lexical lane only, behind docbank's coverage check, and is not scored by the
  hybrid tier. It is reported as `correct`, `incorrect`, `refused` (coverage or lane refusal: the backend declined)
  and `error`; refusals are listed by code and are never a pass or a wrong answer. The two lexical tiers' accuracy
  counts refused and incorrect as not correct, so a coverage refusal still fails the absence tolerance.
- **Latency** is the whole end-user search (version fence, adapter, absence check) per case: p50/p95 and sample
  counts overall and by query type (`known`, `absence`, `other`), with later `--passes` reported separately as
  repeats (first pass: cold; repeats: warm). The proposed 250 ms ordinary keyword budget is the p95 of known-item
  lexical searches, reported apart from the existing 2000 ms overall budget; it fails a lexical tier only with
  `--enforce-keyword-budget` (and a tier with no samples is then unmeasured, not within budget). Hybrid has no
  keyword budget.

## Cited passages

`--passages` is a private file (`librarian-passage-cases/1`; it holds claims, so keep it in an ignored config file):
`{"schema", "cases": [{"id", "paths", "claim", "query"?, "k"?, "locator"?, "locators"?, "expected_content_sha256"?,
"expect"?}]}`. A document match does not prove a citation:

- **Search** reads the pinned section of each of the first 10 hits in the named documents (its own text, minus its
  descendant headings) and counts the case `correct` only when that section holds the claim, at the rank of the
  first such hit (a document root's own text is its preamble: a claim only a heading holds is that heading's). Equivalent passages in different documents or under different anchors count when each holds the
  claim. `wrong-section` is the right document without the claim in any returned section;
  `document_hit_at_k` is what a document-level score would have said of the same cases.
- **Citation** (`locator`, or `locators` with a `local` and a `docbank` anchor where the two index differently)
  resolves the citation, then reads the section it resolves to. Outcomes: `correct`, `wrong-section`,
  `wrong-document`, `stale` (a stale content hash), `missing`, `superseded`, `error`. A case with `expect` `stale`,
  `missing` or `wrong-section` is a negative control: the report must say exactly that; a stale or missing citation
  bound to text is `silently_bound` and fails.
- **Zero evaluated passages is `unproven`**, in the section and in the whole report: never a pass.
  A hybrid passage search that was not `verified` is `unverified` and fails.

## Evidence

`tests/test_retrieval_compare.py` and the committed synthetic eval `python -m tests.retrieval_compare_eval`
(a scratch API-only daemon, 16 documents, an open correction, an unreviewed version and a pending addition; needs
`DOCBANK_BIN`, otherwise the daemon cases skip). The scratch daemon has no embedding binding, so a verified hybrid
answer is simulated by rewriting what the daemon reports about a lexical search; the ranking is the same lexical
ranking, which is the point: the same numbers pass only when the mode really was hybrid. Before this report there was
no hybrid tier, a refused absence was an error or a wrong answer, a locator was a document, and no claim was read.
Instance numbers are recorded in Kata and the pull request only; the live runs belong to docbank#hfnp and
docbank#asc6.
