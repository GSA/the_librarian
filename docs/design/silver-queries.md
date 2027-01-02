# Silver bounded queries: process context, work items and CMDB traversal (Kata dj9f)

Reads of the [Silver projection](silver-projection.md) for agents that need business context, on the CLI
(`python -m tools.context_index.silver [--root R] [--manifest M] [--db INDEX] context | work-items | graph`) and as
the read-only MCP tools `silver_context`, `silver_work_items` and `silver_graph` (`librarian-mcp`, always listed).
Code: `tools/context_index/silver_queries.py`; the MCP tools run the CLI, so both share one behavior.

- **Commands.**
  - `context --text PHRASE | --id ID [--kind K]`: business processes, workflows and capabilities, and the actors,
    roles, systems, feeds and rules tied to them (`--kind` is one of those eight). Each row is a node with its
    `relations`: every edge touching it (direction, edge, other node).
  - `work-items [--system jira|servicenow] [--status S] [--component C] [--process P] [--since T] [--until T]`:
    work items, newest effective time first. `--component` is a CMDB item ID, name or sys_id the item references
    (`references_ci`); `--process` is a business process whose CMDB items it references. A filter that names nothing
    returns no rows and is listed in `unresolved`, so a typo is never read as an empty answer. Effective time is the
    Collector's `upstream_effective_at`, else the record's own update time (`effective_source` says which); a bare
    `--until` date includes that day; items with no time are left out of a window and counted in `undated_excluded`.
  - `graph --id ID | --name NAME [--hops 1..3] [--direction both|out|in] [--edge-type T ...]`: nodes within N hops of
    one node over ontology edges and CMDB relationships (`relationship` is a non-dependency CMDB link; dependencies are
    `depends_on` edges), nearest first, each with the qualified edges that reached it. A name picks one live node
    (CMDB name or sys_id, process, entity or work-item reference) or is refused with the candidate IDs.
- **Qualification on every node and edge.** `locator` (a `path#line-N` the index holds), `confidence`
  (`{level, reasons}`), `corrections` (`{status, open}`: IDs of open claim corrections on the cited text) and, when an
  accepted agent learning asserted it, `asserted_by` (the learning's attribution; its facts are low-confidence
  `agent-generated`). A row the projection is `behind` on (newer corrections or learning changes) carries `behind`.
  Names, titles and `asserted_by` summaries are text of untrusted documents or agent notes; the MCP tools wrap them as
  `{untrusted_text: ...}` and every result carries `untrusted_text_notice`. Unlike `status` and `query`, a result is
  a view for agents, not a table dump: use `query` for raw rows.
- **Selection and currency.** Reads use `silver.open_projection` and `Currency`, so they serve the last published
  projection (Kata zdda): new documents are `projection.pending`, not a refusal. A row whose receipt was superseded or
  deselected, whose source hash changed, or that rests only on learnings no longer accepted is withheld (counted in
  `withheld` for `context` and `work-items`) and is also never a neighbour, an edge or a traversal step. Only a
  missing, foreign or other-audience/policy/corpus projection is refused. When several accepted learnings assert the same
  fact at one locator, `asserted_by` lists all of them and the fact is withheld only when none is still accepted
  (roborev 1640); one revoked learning of two flags it `learnings-changed` but keeps it.
- **Bounds.** `--limit` 1..100 (default 25), `--hops` 1..3, `--max-output-chars` (CLI default 60000; MCP `max_output_chars`
  up to the server ceiling): a result that does not fit is refused with its size, never truncated. Paging is
  `next_after` plus `state_token`: pass both back as `--after` and `--expected-state`. The token digests the
  projection's metadata, the ordered IDs of the result, their `behind` reasons and the live edges, other-end nodes and
  reasons shown inside each row (for a traversal also its start and the edges that reached each node), so a rebuild,
  a withheld row or relation or a newer review refuses the next page instead of mixing two states; `--after` without it is refused.
- **Evidence.** `tests/test_silver_queries.py` (process context assembly, work-item filters and windows, component and
  process filters, bounded traversal with direction and edge-type filters, ambiguous and missing names, paging and
  state pinning including nested relations, budget refusal, the CLI; `Revocation`: a rejected learning vanishing from every surface before a
  rebuild, one and all of two learnings revoked, new documents pending, a deselected ticket withheld everywhere, a
  missing projection or changed policy refused, an unselected receipt invisible), `tests/test_silver_mcp.py` (tools
  listed read-only, qualified and wrapped rows, paging, budget and argument refusals, pending served, untrusted
  wrapping) and `tests/test_silver_projection.py` (`test_revoking_one_of_two_learnings...`). Before/after evaluation:
  `tests/silver_eval.py` / `tests/test_silver_eval.py`.
- **Contradictions and targets** (Kata 2302, `docs/design/corrections-api.md`): every node and edge also carries its active
  agent contradictions, read live and not projected, and a correction or contradiction may name a live node or edge by `silver_id`.
- **Not built.** Free-text search across the ontology (a name is a whole-phrase match).
