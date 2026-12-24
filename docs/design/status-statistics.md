# Status readiness and statistics (Kata x9yz)

Audience: operators and coding agents polling a published index. Before this change `status` ran
`count_index()`, which counts every row of `sections` and aggregates every low-confidence reason, so a
readiness check on a large published index (millions of sections) could outlast a client timeout. Readiness is
now separate from descriptive statistics. No index is rewritten, rebuilt or migrated: `tools/context_index/
index_counts.py` is a new module outside `engine_fingerprint`, so an already published index stays fresh.

## What each call reads

| Call | Reads | Reports |
| --- | --- | --- |
| `status` (CLI), `status` MCP tool, `/readyz`, preflight, intake progress | `documents` rows, `document_confidence` levels, the stores `status` always read | `fresh`, `reasons`, `pending_*`, `stale_*`, `index_published_at`, `documents`, `confidence` `{contract, normal, low}`, validity, corrections, contradictions, integrity, `statistics: {included: false, omitted: [...], request}` |
| `status --statistics` (MCP `status` with `statistics=true`) | the above plus every `sections` row and every confidence reason | additionally `sections`, `confidence.low_reasons` and `statistics: {included: true, basis: "published snapshot", index_published_at}` |

Overlay summaries in default `status` (`claim_corrections`, `agent_contradictions`) keep their drift fields: they
place each stored record against the index, reading the sections of the documents the records name (and, for a
locator that vanished, scanning that one document). That cost follows the number of stored records, never the
corpus's section count, and `tests/test_corrections.py` asserts that no statement scans `sections` unscoped.

`status --statistics` counts on the connection that holds the snapshot `begin()` assessed, and the usual
`recheck()` refuses the answer when a publication swapped in meanwhile, so the counts are one snapshot's, never a
mix. Counts describe the published snapshot, not pending documents. An empty index reports real zeros
(`documents: 0`, `sections: 0`). Nothing is cached, approximated or taken from another snapshot, and a missing
value is reported as omitted (`statistics.included: false`), never as zero.

## Contract changes (migration)

Default `status` no longer carries `sections` or `confidence.low_reasons`; `intake progress` drops
`index.indexed.sections` (and its page card). A caller that needs them passes `--statistics` (or MCP
`statistics=true`). `documents`, `confidence.normal` and `confidence.low`, freshness, refusal exit code and the
stale-report-before-refusal behavior are unchanged, as are `build`, `evals` and every other `count_index` caller,
which keep the exact counts. Use `statistics` for reports and restore smoke tests (`context/retirement.md`); poll
with plain `status`.

## Cost evidence (synthetic)

`python3 tools/diagnostics/status_statistics_benchmark.py --documents 100,400,1600 --sections 30 --baseline-tree
MAIN_CHECKOUT` (documents of 30 headed sections of about 1 KB; baseline = origin/main 3624e69). The
`scanning_statements` column counts SQL statements that read `sections` or aggregate reasons for one `status`
(SQLite trace); it does not depend on the host:

| sections | index | readiness scanning statements | readiness read | `--statistics` read |
| ---: | ---: | ---: | ---: | ---: |
| 3,100 | 16.6 MB | 0 | 0.02 MB | 0.22 MB |
| 12,400 | 66.7 MB | 0 | 0.05 MB | 0.86 MB |
| 49,600 | 291 MB | 0 | 0.17 MB | 3.47 MB |

Readiness reads grow with documents, statistics with sections. Wall-clock timings on this small, warm host are
dominated by Python start-up and the shared freshness checks (about 0.13 s to 1.2 s across the sizes for every
arm), so they show no gap here; the section count only costs on an index too large for the page cache, which this
benchmark deliberately does not build. Tests assert the statement count, not time.

Tests: `tests/test_status_statistics.py`.
