# The Librarian: current-state design

**Audience:** maintainers, operators and their agents.
**What this is:** a description of how the system works today and why, with the
test or code that backs each claim. It replaces the numbered decision records
(0001-0021), which are in git history (`git log -- docs/decisions`).

**What this is not:** a list of rules. Nothing here is a permanent constraint
because it is written here. Where a statement is backed by a test it says so,
and the test is the thing to keep green or deliberately change. Where it is
backed only by reasoning or a one-off measurement, it says that too. Any of it
may be changed when evidence supports a better approach; change the code and
tests first, then update this file in the same PR. Operator procedures live in
[`context/intake.md`](../../context/intake.md) and the [README](../../README.md);
planned work lives in the [ROADMAP](../../ROADMAP.md) and in Katas.

Safety and trust statements (paths, untrusted text, attestation, authority,
tamper, durability, backup) are kept even where no test pins them, and are
marked **(untested)** so a test can be added; they are not weakened by being
restated here.

## Capability docs

Each capability added after this file was split out has its own file in
`docs/design/`. Add one link line per file, in sorted order by file name.

- [Corrections and contradictions API](corrections-api.md): the read-only `corrections` lookup, pinned external source citations, operator write tools, Silver targets and surfacing (Kata 2302).
- [Focused test loop and seeded fixtures](focused-test-loop.md): copyable unittest groups, when to widen them, and the per-test copy of a seeded server instance (Kata jj50).
- [Hybrid search](hybrid-search.md): optional BM25 plus passage-embedding search fused by RRF, the embedding scope and vector sizes, a derived vector store, and `python -m tools.hybrid plan|embed|status` (Kata bdq2).
- [Incremental index publication](incremental-publication.md): in-place update of only the changed selections, its transaction, reader and recovery rules, and the visible clean-build fallbacks (Kata e284).
- [Legacy Docling retirement](legacy-docling-retirement.md): the retired `docling_extract` CLI and `docling-*` intake stages and their refusal (Kata y686).
- [Local-only substrate](local-only-substrate.md): one `local` backend per port; a leftover docbank choice and old vault backups are refused with a clear message (Kata 5rx3).
- [Markdown preamble indexing](markdown-preamble-index.md): `page-<n>` and `line-<n>` citations of text before the first heading (Kata a2kx).
- [PDF failed-page recovery](pdf-failed-page-recovery.md): `cohort recover-failed-pages` re-reads extracted PDFs whose pages failed with a since-fixed code (Kata ajdk).
- [Index publication failures and lookup indexes](publication-failures-and-lookup-indexes.md): the three lookup indexes added without a rebuild, a safe failure code, a non-zero exit and a bounded retry by a later pass (Kata wpv2).
- [Open questions and conflict resolution](open-questions.md): a pending human question about disputed claims, the `questions` and opt-in `propose_question` tools, SME export, read overlays and the atomic `answer` fan-out (Kata d6jk).
- [One hit per document in search](one-hit-per-document.md): an unscoped search returns each document's best section with a `more_in_document` count; a `path`-scoped search keeps every section (Kata qbft).
- [Recency and validity ranking](recency-ranking.md): current documents rank ahead of expired ones, ties go to the newest effective date, and `cohort document-dates` / `cohort editions` are dry-run reports (Kata cmdj).
- [Review model switch](review-model-switch.md): `cohort set-model`, the policy reviewer as the default `--model`, and which reviews a switch repeats (Kata 8vsk).
- [Section anchors and citation resolution](section-anchor-resolution.md)
- [Silver projection](silver-projection.md): work items, CMDB and an evidence-backed process/domain ontology (Kata fqr3).
- [Silver bounded queries](silver-queries.md): `context`, `work-items` and `graph` over the projection, CLI and MCP (Kata dj9f).
- [Small cohort updates: publication cost](small-update-publication.md): where a publication spends its time and which repeated verifications it no longer pays (Kata 09np).
- [Snapshot reader](published-snapshot-reader.md): one open, assess, recheck and stamp session for published reads, and the shared version boundary (Kata 52v7).
- [Snapshot reads](published-snapshot-reads.md)
- [Status readiness and statistics](status-statistics.md): `status` reads no section; exact section and low-confidence-reason counts are opt-in with `--statistics` (Kata x9yz).
- [Substrate identity map](substrate-identity-map.md)
- [Test suite value and cost](test-suite-audit.md): what a retained test must prove, the runner's module timing report, and fsync-bound local runs (Kata tvc1).

## Topic files

The body of this document lives in one file per topic under
`docs/design/current-state/`, one link line each in sorted order by file name.
A new capability gets its own new file instead (see "Capability docs"). Section
numbers cited in the text ("section 3") are the heading numbers in these files.

- [Assumptions worth revisiting](current-state/assumptions-worth-revisiting.md) (section 8)
- [Backups](current-state/backups.md) (section 4)
- [Catalog validation, writers and cost](current-state/catalog-validation-writers-and-cost.md) (section 5)
- [Distribution and runtime](current-state/distribution-and-runtime.md) (section 2)
- [Identity and stores](current-state/identity-and-stores.md) (section 1)
- [Intake and review](current-state/intake-and-review.md) (section 3)
- [Observation: audit log and diagnostics](current-state/observation-audit-log-and-diagnostics.md) (section 6)
- [Relationship traversal](current-state/relationship-traversal.md) (section 7)
