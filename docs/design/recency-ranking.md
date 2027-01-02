# Recency and validity ranking (Kata cmdj)

Search used to rank by BM25 alone, so an expired edition could outrank its replacement and an older archive ingested
later won exact ties through its higher receipt number. Audience: operators and agents who retrieve evolving policies
and multi-edition documents. All examples use synthetic data.

- **One rule.** `tools/context_index/recency.py` (`rank`, `Candidate`) orders a lane's candidates. Relevance stays
  first; the rule only (1) puts `current` documents ahead of `expired` and `not_yet_effective` ones, (2) orders
  exactly tied hits, and near ties (within 2% relevance) inside one declared edition family, newest effective date
  first when every hit has one, else by receipt number (an unknown date is never guessed), and (3) ranks an
  edition dated after `as_of` behind the ones already in force. The lexical lane (`lexical_search`) calls it;
  a hybrid lane passes its own fused relevance (higher is better) to the same function. `low_confidence=last` and
  `exclude` keep their meaning; `include` no longer leaves expired text ahead of current text.
- **Effective dates.** A declared `effective_from` (`declared-validity`) wins; otherwise a Collector batch's
  `upstream_effective_at` is recorded in the document's index metadata (`effective`, basis
  `collector-effective-at`) at build time. Without either, only receipt order exists (`catalog-ingested-at`).
  Changing the engine changes its fingerprint, so an index must be rebuilt before `effective` appears.
- **Lineage.** An expired document's `validity` block carries `newer_version`, a locator that `get` resolves, when a
  current successor is in the selection (`current_successors` already listed the receipts).
- **Dry-run reports** (read-only; the ledger, catalog, validity store and originals are never changed):
  - `cohort document-dates --root R [--report F] [--declarations-dir D]` counts documents by date basis
    (`collector-effective-at`, `explicit-document-date` from one unambiguous `Effective: YYYY-MM-DD` line near the
    top, `catalog-ingested-at` only) and how many are ambiguous or already declared. `--declarations-dir` writes
    `document-validity-v1` files of `effective_from` declarations for the explicit dates, for `validity intake`.
    Running it on a live instance is an owner decision.
  - `cohort editions --root R [--min-similarity X] [--report F] [--declarations-dir D]` groups documents whose
    extracted text overlaps (same normalized stem, or any stem at 0.9 overlap, so a renamed copy joins) and emits
    `document-validity-v1` successor declarations (`effective_to`, `superseded_by`) only for families whose
    version numbers and dates agree. Generic names with different content are not families; unordered, undated or
    conflicting families are listed but never declared.
- **Tests.** `tests/test_recency.py`, `tests/test_recency_search.py`, `tests/test_intake_editions.py`;
  `python -m tests.recency_eval` is the synthetic before/after over a v1/v2/v3 family plus a late-ingested copy
  (hit@1 0.5 to 1.0, no historical `as_of` regression).
