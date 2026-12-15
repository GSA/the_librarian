# The Librarian MCP adapter

Stdio tools over the local reader and native review-event store: read-only, plus an opt-in
`record_learning` write (`--learning-writes --agent-label LABEL`) that appends attributed,
low-confidence agent learnings to their own store, and an opt-in `propose_correction` write
(`--correction-writes --agent-label LABEL`) that appends attributed, unverified contradictions of an
indexed claim to another; neither changes source text, catalog or reviews.
Install from the toolkit root with `python -m pip install ./tools/context-mcp`.
This package is the adapter, not the complete reader distribution; retain the
toolkit source files and provide their explicit paths.

This install is also the toolkit's only Python dependency declaration: the
review-event store, reader and context index use the `jsonschema` it provides
(there is no separate requirements file). Pin policy: `mcp` is exact
(`mcp==2.2.0`) because its API is the adapter contract and `librarian-preflight`
refuses any other version. `anyio` and `jsonschema` take compatible ranges below
the next major version; the lower bounds are the floors `mcp` 2.2.0 itself
requires on Python 3.14 (`anyio>=4.10`, `jsonschema>=4.20`), and the test suite
passes at both those floors and at the latest releases. Transitive dependencies
are unpinned and there is no lock file. Raise a floor when code needs a newer
API; move an upper bound only after the suite passes on the new major version.

The distribution name is `the-librarian-mcp`, the module is
`the_librarian_mcp`, the commands are `librarian-mcp` and
`librarian-preflight`, and the MCP protocol identity is `the-librarian`.
The earlier `qualified-context-*` names were removed on October 21, 2026;
update each MCP client configuration explicitly, since no alias remains.

## Remote transport

`--transport streamable-http` serves `/mcp` (stateless, JSON responses) instead of stdio, with `--host`
(default loopback), `--port` and exactly one authentication method: `--bearer-token-file` (repeatable; not accessible
to other users; lines of at least 32 characters, `#` comments), `--bearer-token-env NAME`, or `--proxy-auth-header NAME`
(a reverse proxy that does OIDC login and is the only route to the port; optional `--proxy-allowed-subjects-file`).
`/healthz` and `/readyz` are unauthenticated; every other path needs credentials. A non-loopback `--host` without
authentication, and `--insecure-no-auth` off loopback, refuse to start. Transport options are refused with stdio.
Tools and result shapes are identical to stdio. See `context/containers.md` in the toolkit.

The toolkit root README describes empty initialization, external policy and
content selection, preflight, source packaging and permission boundaries.
No organization data or demonstration corpus is bundled.

## Selection boundary for `catalog` and `review_events`

`search` and `get` show only the published selection. `catalog` and `review_events` follow the same
boundary by default: they read the receipts named by `config/selection.json` `renditions[]` (with
each receipt's sources, artifacts and relationships, and the events whose `source.receipt_id` is one
of them), and `total_matching`, `next_after` and `summary` count only that scope. Their `state` holds
only `state_token` and `scope`, because whole-store counts would describe unselected records. Both
refuse a stale index, like `get`. Free text in review events (evidence `quote`/`pointer`,
`uncertainties`, `reason`, `correction_reason`, `scope.description`, relationship `scope`/`basis`) is
model-written from untrusted documents; the response wraps each as `{"untrusted_text": ...}` and sets
`untrusted_text_notice`. The stored events are unchanged. Documents listed in `documents[]` have no
receipt and do not appear in `catalog`.

`--expose-catalog` (off by default) lifts both limits: whole-catalog records and counts, all events,
no freshness check on `catalog`, and the same untrusted-text wrapping. `status` returns
`expose_catalog`, and every audit record carries it. Clients that listed unselected receipts through
`catalog` must now ask the operator for this flag.

## Why is a path not indexed? (`omission`)

`omission(path | receipt, system?)` reads the intake ledger read-only and answers one inbox path or one
receipt: `indexed`; `not-indexed` with a `disposition` (`excluded`, `needs-reader`, `needs-runtime`,
`unreadable`, `empty`, `over-limit`, `skipped-asset`, `skipped-artifact`, `unsafe-path`, `failed`,
`changed-since-intake`, `not-processed`, `pending-review`, `rejected`, `deferred`, `exception`,
`deselected`, `not-selected`) and a body-free `reason` code (rule id, refusal or review code); or
`unknown`, which means intake recorded nothing and is not the same as `not-indexed`. `inbox_file:
missing` marks a path a later ingest run no longer found (moved or deleted). It lists nothing and holds
no document text. By default the answer carries no system label, receipt ID or ledger state, and a
`duplicate-of:<receipt>` reason names the receipt only when that receipt is selected; `--expose-catalog`
adds them (an inbox path the caller did not supply is wrapped as `{untrusted_text: ...}`). It refuses a
stale index. An instance upgraded from a ledger without the `omissions` table gets it from the next intake
writer; until then the tool reports `unavailable`, and a path not seen since reports `unknown`.

## Version-pinned reads

`get` takes an optional `expected_source_hash` (the 64-character SHA-256 `source_hash` an earlier read
returned for the locator's document); `get_many` takes `expected_source_hashes`, a map from a requested
locator, exactly as given, to its pinned hash. When the selected document holding that locator now has a
different hash, the read (or that request in the batch) returns `status: "stale"` with
`expected_source_hash`, `current_source_hash`, `path`, `receipt_id` (extracted renditions; `null` for
`documents[]`) and `replacement_locator` (the bare document path when the pinned anchor is gone), and no
text. Reread the replacement locator and re-qualify what
the earlier read supported. Only the requested document is pinned, not context drawn from other
documents; a superseded receipt still returns `status: "superseded"`. Omitting the pin leaves reads
unchanged. The CLI takes `get --expected-source-hash=HASH` and repeated
`get-many --expected-source-hash=LOCATOR=HASH`.

## Document validity (`as_of`)

`status`, `search`, `get` and `get_many` take an optional `as_of` date (`YYYY-MM-DD`; default today in
UTC). An operator declares a receipt's window and successors append-only with
`python -m tools.review_events.validity declare --receipt D12 --effective-from 2025-01-01
--effective-to 2025-12-31 --superseded-by D40 --reason "..."` (or `intake FILE` for a
`document-validity-v1` file); readers never write. Each document in a result then carries `validity`:
`state` is `current`, `expired` (`as_of` after `effective_to`) or `not_yet_effective` (`as_of` before
`effective_from`); both ends are inclusive, and a document with no declaration is `current` with
`declared: false`. `superseded_by` lists each declared successor (`receipt_id`, `locators`,
`in_selection`, `state`, at most 16), and an expired document adds `current_successors`: the successors
in force on `as_of`, following expired ones further along the chain. Expired and not-yet-effective text is
returned, never hidden, but its confidence is low with the stable reason `expired-document` or
`not-yet-effective` (so `search` `low_confidence=last|exclude` orders or counts it like other low-confidence
text). Results echo `as_of` once a store exists or the caller passes it; `status` returns
`validity.documents` counts by state. A malformed date or an invalid store refuses the read. An
instance without the store reads exactly as before.
## Numeric conflict candidates

`find_conflicts(query, limit?, path?)` (CLI `find-conflicts QUERY [--limit N] [--path P]`) is a read-only,
model-free precursor to contradiction-driven corrections. It runs the literal `search` (at most 20 hits,
the default), splits each hit's indexed text into whole sentences, keeps the sentences that contain every
query term (the section title counts) and extracts quantities that name their unit: money (`$5,000`,
`2.5 million dollars`, `EUR 300`), percentages, durations (`30 days`, `two weeks`, `5 business days`) and
dates with a year (ISO, `December 14, 2026`, `14 December 2026`, `12/14/2026` read month first). Units
normalize within a dimension: one currency, fixed-length durations (compared in seconds), calendar
durations (months) and business days; different dimensions never conflict (`90 days` is not compared with
`3 months`). Two sentences from different documents conflict when each has a value the other lacks and
their remaining words overlap (`context_similarity` at least 0.2); linked pairs form one candidate.
`conflicts[]` gives `kind`, `dimension`, `unit`, `documents`, `match_confidence` (`level`
`high`/`medium`/`low` from that overlap, lowered one step when a source is low confidence) and `values[]`,
each with `evidence[]`: `locator`, `source_hash`, `receipt_id`, `matched`, the hit's `confidence`
(and any `origin` or `corrections`), `source_dates.ingested_at` (the catalog commit time of the receipt;
the document's own date is not extracted) and `quote`, the sentence wrapped as `{untrusted_text: ...}`.
Candidates are not verdicts: read each locator with `get`, weigh what each source covers and its
authority, and record a correction only when you confirm one. An empty result never shows that the
sources agree; no hits returns the usual `absence` classification.
## Section outline and paged reads

`outline(locator)` lists the headings under a document path or one section, with no source text. Each
entry has `locator` (read it with `get`), `title`, `kind`, `depth` (0 is the requested locator),
`parent_locator`, `line_start`/`line_end`, `characters` (the section's complete text, with its
subsections) and `own_characters` (its lead-in before the first subsection). The response carries the
document `source_hash`. A rendition (extracted document) lists its heading spans at depth 0. A locator of
a superseded receipt returns `status: "superseded"` with `replacement_locator`, and no headings. The CLI
is `outline LOCATOR [--max-output-chars N]`; a result over the budget is refused, never truncated.

`get` takes an optional `offset` to read a section that does not fit `max_chars` in pages. Start at 0 and
pass each response's `page.next_offset` until `page.complete` is `true`. A page holds whole physical lines
of the requested text, starting at `offset`, plus every piece of required context (document introduction,
ancestor lead-ins, table headers, configured context, and the reference-link definitions that page's own
text needs), all within `max_chars`. Context repeats on each page; it is never shared or cut. `page` gives
`offset`, `next_offset` (`null` on the last page), `complete`, `total_characters` (the whole requested
text), `characters` (this page's text) and `context_characters`. Concatenating the `selected-section`
pieces of every page reproduces the section exactly; each piece's `line_start`/`line_end` locate its lines.

Each page carries its own pieces' confidence and claim corrections. A correction marks the page whose lines
hold its claim, and both pages when a page boundary cuts the claim; a drifted correction marks every page.
`max_chars` and `max_output_chars` still refuse rather than truncate: a budget too small for the context
plus one line fails with the characters needed. An `offset` that is not a `next_offset` a previous page
returned (not on a line boundary, or past the end) is refused. Without `offset`, `get` is unchanged.
Pass `expected_source_hash` on every page: a document edited between pages returns `status: "stale"`
instead of mixed text, and a superseded locator still returns `status: "superseded"`. `get_many` does not
page.

## Answer checking

`check_answer(answer, citations, as_of?, max_output_chars?)` (CLI `check-answer --answer TEXT | --answer-file FILE|-
--citation LOCATOR[=SOURCE_HASH]...`) is a read-only, model-free check that a drafted answer's checkable claims
appear in the text it cites (Kata p0m0). `citations` holds at most 10 `{locator, source_hash?}` items; the answer
is at most 20,000 characters. A bare rendition path stands for all its records. It reads only the cited locators.

Two kinds of claim are checked:

- **Quotes**: double-quoted spans (straight or curly) of at least 8 characters in all; shorter ones are counted in
  `quotes_skipped_too_short`. A quote is supported when its words appear in one cited section after whitespace,
  typographic quote/dash and NFKC folding; `...` or `…` between segments requires every segment, short ones
  included, in order, in one section. A figure inside a quote belongs to the quote.
- **Figures**: the quantities `find_conflicts` extracts (money, percentages, durations, dates with a year),
  normalized the same way (`$5k` equals `5,000 dollars`; `90 days` and `3 months` are different dimensions). Bare
  numbers and other statements are not checked.

Each claim is `supported` (found, a cited sentence with the same value shares at least 65% of the answer
sentence's other words), `unsupported` (not in the cited text; `reason` is `not-in-cited-text`, or
`different-value-cited` with `cited_values`), `ambiguous` (the value appears only under different words, or cited
sources give different values) or `stale` (no usable citation supports it and a cited source changed, was
superseded, failed the integrity audit or is not in force on `as_of`; re-read it with `get`). `overall` is the
worst status (`unsupported`, then `stale`, then `ambiguous`) or `supported`, or `no-checkable-claims`.

`citations[]` repeats each locator's `evidence-check` state (`current`, `corrected`, `stale`, `superseded`,
`missing`, `integrity-changed`, or `expired-document` / `not-yet-effective` from declared validity windows) and
`usable`. Only `current` and `corrected` citations support a claim; an open correction is listed on the citation.
Pin `source_hash` to the hash you read so a later edit shows as `stale`. Quoted sentences arrive as
`{untrusted_text: ...}`. A result shows that wording and figures appear in the cited text; it is not a verdict on
whether the answer is true, complete or correctly scoped.

## Full-text audit log

`--audit-log [PATH] --agent-label LABEL` opts into a full-text audit of every
tool call, separate from the body-free diagnostics below. Each
`librarian-mcp-audit-v1` JSONL record holds the label, tool, complete
arguments, outcome, the complete text returned to the client, its SHA-256, and
the locators, source hashes and record ids it mentions. A bare `--audit-log`
writes `.local/audit/<label>-mcp-access.jsonl`; any path must be a `.jsonl`
file below `<root>/.local` without symlinks. Files are 0600 in a 0700
directory, appended with fsync and rotated into `<name>.<n>.jsonl` before
exceeding 64 MiB; nothing is truncated or deleted. A write failure returns an
error instead of the result. The log contains corpus text and agent queries;
it is never retrieval context and no tool reads it. Summarize it without bodies:

```
librarian-audit --root <root> report [--log PATH]
```

See the [current-state design](../../docs/design/current-state.md) (observation).

## Agent learnings

`learnings` is always listed and reads the instance's agent-learning store (`tools.review_events.learnings`),
returning entries marked `origin: agent-learning`, `confidence: low`, with who, when, basis, unverified
citations and disposition. `record_learning` exists only when the server starts with `--learning-writes`,
which requires `--agent-label`: that label (as `agent:<label>`) is the stored author, and the tool accepts
no actor argument. Each write is bounded, idempotent per `request_id`, and recorded in the audit log when
one is enabled. An operator disposes of entries with the store's CLI; see the
[toolkit README](../../README.md#agent-learnings).

## Agent contradictions

`contradictions` is always listed and reads the instance's contradiction store
(`tools.review_events.contradictions`), returning entries marked `origin: agent-contradiction` with who, when,
`authority_relation`, a one-line guidance for that relation, the contradicting source `{kind, ref, observed_at,
observed_behavior}` (the summary wrapped as `{untrusted_text: ...}`) and disposition. `propose_correction`
exists only when the server starts with `--correction-writes`, which requires `--agent-label` and
`--max-output-chars` of at least 4000. Its arguments are `locator`, `claim`, `source_hash`, `source`,
`authority_relation`, `request_id` and optionally `receipt_id`, `task_ref` and `session_ref`; the server checks
the quoted claim and `source_hash` against the fresh index before it stores anything, requires a pinned
contradicting source (a full 40-hex commit, never a branch), and takes the actor from the label. Each write is
bounded, idempotent per `request_id`, suppresses a repeat of an active report and appears in the audit log
when one is enabled. Active contradictions are listed next to the text they dispute in `get`, `get_many` and
`search` and counted in `status`, without changing any confidence label. See the
[toolkit README](../../README.md#agent-contradictions).

## Retrieval diagnostics

`--diagnostics-log <path>.jsonl` opts into body-free retrieval diagnostics,
written by `tools/diagnostics/retrieval_log.py`. The path must stay within
`--root`. Omit the flag and nothing is recorded, which is the default.

`search` is observed in full: hit, empty with the absence classification the
reader computed, or an error exception class name. `get` and `get-many` are
observed only as a bare count; no locator is recorded, so the log cannot say
which records were read and is not a basis for pruning selection. No
search-to-read ratio is reported, because that number cannot distinguish an
unconvincing search excerpt from a question the search result already answered.
`status`, `outline`, `catalog` and `review-events` write nothing. Query text, locators,
excerpts, prompts and model output are not representable in a record, so they
cannot be written. A logging failure refuses the result rather than returning
it silently.

Read and bound the log with the writer's own CLI:

```
python tools/diagnostics/retrieval_log.py report [--since-days N]
python tools/diagnostics/retrieval_log.py prune --keep N
```

`report` separates the collection-gap rate (`absent-corpus`: nothing on the
subject is indexed) from the findability-gap rate (`present-uncombined`: the
terms are indexed but never co-occur), and reports raw search and read counts.
Diagnostics are never retrieval context, never a review, never evidence about
any subject matter, and never change selection, ranking or qualification. An
absence classification reports what is indexed; it never shows that a fact does
not exist.
