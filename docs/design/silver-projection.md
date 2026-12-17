# Silver projection: work items, CMDB and an evidence-backed process ontology (Kata fqr3)

Part of the derived stores described in [current-state.md](current-state.md). It is a rebuildable SQLite file
beside the context index (`<index name>.silver.sqlite3`, application ID `LSLV`, schema `tools/schemas/silver.sql`),
not a graph server and never an authority: delete it and `silver build` recomputes it.

- **Inputs.** Only what the published `LCTX` index holds: the selected, qualified text renditions (their retained
  `extraction.json` lines, re-hashed against the index), the verified `origin.collector` declaration of each
  structured record's submission sidecar (Kata 97fv), the claim-correction store and the accepted agent learnings.
  An unselected or withheld receipt contributes nothing; a superseded revision is history, not a current row.
- **Tables.** `work_items` and `work_item_revisions` (Jira `normalized-ticket`; ServiceNow `incident`, `problem`,
  `change_request`), `cmdb_items` (`sys_id`, name, `sys_class_name`, operational status), `cmdb_relationships`
  (`cmdb_rel_ci` parent, child, type), `business_processes` (process, workflow, capability), `domain_entities`
  (actor, role, external feed, system, rule), `ontology_edges` and `evidence`. Collector `observed_at`,
  `upstream_effective_at` and `scan_completeness` are kept apart on each structured row. ServiceNow rows are keyed by their `instance` as well as number or `sys_id`, and CMDB joins stay inside one instance.
- **Evidence on every node and edge.** Each row has a main `locator` (`<extraction path>#line-N`, a locator the
  index holds), the document's source hash and receipt, a `confidence-v1` label and an `open`/`resolved`/`none`
  `correction_status`. The `evidence` table lists every locator behind a node. A partial Collector scan gives the
  `partial-scan` reason; an open claim correction placed on the cited line (or, for a structured record, anywhere
  in it) adds `open-correction`; an accepted learning's facts are `agent-generated`, keep every corpus citation the index holds as evidence and carry the learning's ID, summary, actor and time (`attribution`). A node's label is normal when any
  of its evidence is normal, otherwise it carries every reason; an open correction on any evidence always stays as an
  `open-correction` reason. Nothing is dropped.
- **Rule-based extraction, no model.** A structured record yields the fields it holds. Prose yields a fact only from an
  explicit labelled line outside fenced code (a fence closes only on a matching, at least as long delimiter; `Process:`, `Workflow:`, `Capability:`, `Actor:`, `Role:`, `System:`,
  `Feed:`, `Rule:`, `Governed by:`, `Depends on:`, `Uses CI:`; `silver_records.statement`); unlabelled text produces
  nothing. Entity lines join the preceding process (`participates_in`, `governed_by`); `Depends on:` and `Uses CI:` resolve to
  a node of exactly that name or are counted in `unresolved_references`. CMDB `Depends on::Used by` relationships give
  `depends_on` edges, a work item's `cmdb_ci` field (ServiceNow) or an explicit `Affects CI:` / `CI:` line (Jira `description_text` and
  comment `body_text`, as the Collector's `normalized-ticket` holds them; `description` is a fallback) gives `references_ci`
  (never guessed: no match or two matches is unresolved; a ServiceNow record names items of its own instance, a Jira ticket,
  which carries none, names an item of any instance only when one answers), and the catalog's version chain gives `supersedes` edges and `work_item_revisions`.
- **Reads serve the last published projection (Kata zdda).** New manifest entries, newly indexed receipts, a rebuilt
  index, a new correction or an accepted learning never refuse a read; the projection is a snapshot. Only a missing or
  foreign file, or one written by other code or for another audience, policy fingerprint or corpus root than the instance
  has *now*, is refused. `live_boundary` reads those three from the instance at read time (not from the index, which a
  rebuild would update), so a changed policy boundary refuses reads before any index rebuild. `status`
  and `query` carry `projection`: `projection_current`, `metadata_differs`, and `pending` (documents selected or indexed
  but not projected: a count and up to 20 paths; and `deselected`, projected documents the manifest no longer selects).
  `projection_current` is false on pending or deselected documents and on any in-place manifest or metadata change, and
  none of those blocks an unrelated read. Each row, and each edge, is judged against the sources its evidence cites
  (`Currency`): a row whose cited receipt was superseded or deselected, or whose source hash changed, is withheld and counted
  in `withheld`; a row whose cited locator has different open claim corrections, or a different set of accepted learnings,
  than it was built with stays and carries `behind` (`corrections-changed`, `learnings-changed`). A row whose evidence
  rests only on learnings that are no longer accepted (rejected, retracted, superseded or gone from the store) is withheld
  (`learning-revoked`) before any rebuild; one that still has other evidence, such as the document's own statement, stays
  and is flagged `learnings-changed`. An unreviewed, rejected or
  retracted learning is not Silver input, so recording one changes nothing (the file records a digest of the accepted
  learning IDs, not the store's state token).
- **Publication.** The file records the index's metadata, the correction state token, that digest and this module's
  fingerprint. `build` stays strict: it needs a current index (no pending documents), writes a private temporary file under the
  publication lock, integrity-checks it, and renames it into place only if the manifest, index and overlays are unchanged; on
  any failure the prior file stays. No clock or random value reaches a row, so the same state rebuilds the same rows.
- **Commands.** `python -m tools.context_index.silver [--root R] [--manifest M] [--db INDEX] build | status |
  query --table T [--text WORDS] [--id ID] [--limit N]`. `query` is read-only, serves the published file and returns each row with its
  confidence codes, evidence and every touching edge (direction, other node, evidence). Output is discovery only;
  cite by reading the evidence locators with `get`.
- **Evidence.** `tests/test_silver_projection.py` (`RecordTests`; `ProjectionTests`: normalization, typed edges cited
  to index locators, no guessed CI, partial scan and revision propagation; `OntologyTests`: labelled statements, ambiguous CI names,
  unlabelled prose, unresolved dependencies, open correction, accepted learnings with every indexed citation and their attribution, CLI; `SelectionBoundaryTests`;
  `FreshnessTests`: determinism, a foreign or missing file refused, new documents served as pending, corrections and accepted
  learnings flagging only their rows, an unreviewed learning changing nothing, a superseded receipt withheld, a changed policy boundary refused before any index rebuild, a deselection and an in-place
  manifest change reported without blocking reads, revoked learnings withheld, a failed build keeps the prior file).
  Retrieval-quality eval: `tests/silver_eval.py` / `tests/test_silver_eval.py` (synthetic corpus, six business
  questions; search alone answers three, the projection all six, each with locators the index holds; three new tickets added after the build leave every
  old question answered, are reported pending, and are projected by the next build; and a rejected learning and a deselected ticket are withheld before a rebuild while the
  other questions still answer).
- **Not built.** Agent corrections that name a Silver node ID are Kata a420 (the bounded query surface is
  [silver-queries.md](silver-queries.md)). Process extraction from unlabelled prose needs a measured, model-free or reviewed approach first.
