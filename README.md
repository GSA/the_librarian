# The Librarian

The Librarian turns a program's documents and operational exports into a
reviewed, source-cited knowledge base for AI coding and analysis agents. It
catalogs source files, extracts readable text, records policy reviews and claim
corrections, and serves qualified answers over a local **Model Context Protocol
(MCP)** server.

> **Project status:** Tested on synthetic fixtures in temporary workspaces.
> All ingestion commands are operator-run and resumable through a local SQLite
> ledger; nothing watches folders or modifies upstream systems.

## How the tools fit together

The Librarian is the **Silver (business context)** layer in a four-product
open-source suite:

| Product | Layer | Role |
| --- | --- | --- |
| [The Collector](https://github.com/GSA/the_collector) | **Bronze** | Read-only source connectors (Jira, Confluence, Gmail/EML, Google Drive, ServiceNow, dropbox) and `collector.receipt/v1` provenance |
| **The Librarian** (`GSA/the_librarian`) | **Silver (Business)** | Extraction, standing-policy qualification, claim corrections, work-item and CMDB projections, evidence-backed business-process and domain ontology, and cited MCP retrieval |
| **The Explorer** (`GSA/the_explorer`, planned) | **Silver (Code/Cloud) + Gold** | Read-only repository/cloud graph indexing correlated with Librarian business context |
| [Engineer](https://github.com/GSA/the_engineer) | **Coding Platform** | Local AI workstation where agents query The Librarian over MCP while building and reviewing changes |

The Librarian turns what The Collector captures into qualified corpus
renditions, normalized business, work-item and CMDB projections, and an
evidence-backed business-process and domain ontology. Its purpose is to teach
other agents how a program's processes, rules, workflows and systems work
(Engineer while refining and coding, The Explorer while rationalizing code and
cloud capabilities). Planned ontology and projection work is in the
[roadmap](ROADMAP.md#post-10-medallion-silver--cross-product-boundaries).

**Acquisition boundary:** The Librarian adds no new external connectors or raw
centralization features. Acquire every new source (Jira, Confluence, Gmail/EML,
Google Drive, ServiceNow, human dropboxes) with The Collector. The existing
local intake commands (`submit-file`, `drop-scan`, `drop-submit` and cohort
`--inbox`) stay supported, so deployed instances need no migration.

This repository ships with zero program data. Each program runs in its own
separate **instance copy** ([below](#instance-copies)) whose content and local
configuration stay in gitignored instance paths (`sources/`, `documents/`,
`.local/`, and `config/*.local.json`, configurable through policy).

## Setup

Requirements: Linux, **Python 3.14+**, and SQLite with FTS5 support.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install ./tools/context-mcp
.venv/bin/python -m tools.initialize      # creates empty stores under .local/
.venv/bin/librarian-preflight --root "$PWD"
```

If the host lacks `ensurepip`, run `python3 -m venv --without-pip .venv` and
`python3 -m pip --python .venv/bin/python install ./tools/context-mcp`.

**Optional format runtimes** (details in
[tools/extraction/README.md](tools/extraction/README.md)):
- **Legacy Office (`.doc`, `.xls`, `.ppt`, `.vsd`):** run
  `.venv/bin/python -m tools.extraction.provision_libreoffice install` (rootless,
  checksum-verified) or `install-system` (sudo + bubblewrap), and check with
  `.venv/bin/python -m tools.extraction.office_runtime status`.
- **PDFs and images:** provision the isolated Docling runtime described in
  [tools/extraction/README.md](tools/extraction/README.md).

### Development and agent worktrees

Every clone or Git worktree needs its own `.venv` with an editable MCP adapter
install before running tests:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e ./tools/context-mcp
.venv/bin/python -m unittest discover -s tests -v
```

Always run tests with `.venv/bin/python`, not bare `python3` (`No module named
'mcp'` means the interpreter lacks `tools/context-mcp/pyproject.toml`).
Development checkouts do not need `tools.initialize` because tests create
temporary workspaces. See [CONTRIBUTING.md](CONTRIBUTING.md) and
[AGENTS.md](AGENTS.md) for contributor and agent rules.

## Ingesting files

Only documents and renditions listed in `config/selection.local.json` (or
`config/selection.json`) are published into the search index. Choose the intake
path that matches your source:

| Source | Command | What happens next |
| --- | --- | --- |
| **Read-only inbox folder** (recommended; pairs with `collector export cohort-inbox`) | `tools.intake.cohort qualify` | One resumable command ingests, extracts, model-reviews against your standing policy, selects, and publishes what qualifies |
| **Marked drop folder** (pairs with `collector export librarian-drop`) | `tools.intake.cli drop-scan` / `drop-submit` | Registers files and provenance descriptors; follow with extraction, review, selection, and index refresh |
| **Collector evidence batch** (pairs with `collector export evidence-batch`) | `tools.intake.evidence ingest` / `qualify` | Registers Jira, ServiceNow and CMDB records with exact hash and receipt bindings, then (with `qualify`) reviews, selects and publishes them; the newest revision replaces older ones |
| **Single local file** | `tools.intake.cli submit-file` | Stages and registers one file in the catalog; follow with extraction, selection, and index refresh |
| **Agent-generated Markdown tree** | `tools.intake.cohort qualify --agent-origin FILE` | Qualifies like an inbox cohort, but marks every published item low-confidence `agent-generated` |

### 1. Qualify a read-only inbox folder (`cohort qualify`)

Classify an inbox first (dry run), then run `qualify` to ingest, extract,
review against a standing policy via your configured USAi model, select, and
publish in one resumable pass:

```sh
.venv/bin/python -m tools.intake.cohort classify --root . --inbox /path/to/inbox

.venv/bin/python -m tools.intake.cohort qualify --root . --inbox /path/to/inbox \
  --system my-inbox --actor "$USER" --policy config/standing-policy.local.json \
  --manifest config/selection.local.json --models-config /path/to/models.json \
  --model MODEL --context documents/CONTEXT.md
```

- **Interrupted runs:** Re-run the same `qualify` command to resume, or run
  `.venv/bin/python -m tools.intake.cohort publish --root . --policy config/standing-policy.local.json --manifest config/selection.local.json`
  to publish already-saved selections immediately without model calls.
- **Progress view:** Watch an active run via
  `.venv/bin/python -m tools.intake.cli --root . progress --format text` or
  `progress-serve` (`http://127.0.0.1:8765/`).
- **Exclusions and deselection:** Copy
  [config/intake-exclusions.example.json](config/intake-exclusions.example.json)
  to `config/intake-exclusions.local.json` to skip low-value paths before model
  review, or run `tools.intake.cohort deselect` to prune existing selections.
- **Agent-written cohorts:** Declare generator metadata from
  [config/agent-origin.example.json](config/agent-origin.example.json) and pass
  `--agent-origin FILE` so hits carry `agent-generated` provenance.

Full intake recovery, archive expansion, and re-review workflows are documented
in [context/intake.md](context/intake.md).

### 2. Submit a single file or drop folder

```sh
.venv/bin/python -m tools.intake.cli --root . initialize   # once per instance
.venv/bin/python -m tools.intake.cli --root . submit-file ~/memo.pdf \
  --submission-id memo-001 --format pdf --actor "$USER" --reason "Register memo"
```

For a folder containing `.librarian-drop` and `<name>.submission.json` sidecars,
run `drop-scan --drop DIR` to preview and `drop-submit --drop DIR` to register.
After extracting (`tools.extraction.extract` or `tools.extraction.docling_extract`),
recording reviews (`tools.review_events.event_store`), and adding entries to
`config/selection.local.json`, refresh the index:

```sh
.venv/bin/librarian-preflight --root "$PWD" \
  --manifest config/selection.local.json --refresh-index
```

## MCP for consumer agents

`librarian-mcp` serves qualified business context over stdio (`--root` must be
an absolute path to the instance):

```json
{"mcpServers": {"the-librarian": {
  "command": "/abs/instance/.venv/bin/librarian-mcp",
  "args": ["--root", "/abs/instance",
           "--manifest", "/abs/instance/config/selection.local.json"],
  "timeout": 60}}}
```

Add `--audit-log --agent-label <agent>` to record full-text MCP access logs in
`.local/audit/<agent>-mcp-access.jsonl` (summarize without bodies via
`librarian-audit --root "$PWD" report`). Full adapter flags and response shapes
are in [tools/context-mcp/README.md](tools/context-mcp/README.md).

Exposed MCP tools:
- `status(as_of?)` — check index freshness, confidence counts, claim corrections, document counts by validity, and integrity flags.
- `search(query, limit?, path?, low_confidence?, as_of?)` — keyword search across indexed sections (`low_confidence`: `"include"`, `"last"`, or `"exclude"`). Follow hits with `get` before citing.
- `find_conflicts(query, limit?, path?)` — candidate numeric disagreements (money, percentages, durations, dates) among the literal search hits (at most 20), grouped with locators, source hashes, quoted sentences (`{untrusted_text: ...}`), ingestion times and confidence. Read-only and model-free; candidates are not verified contradictions ([details](tools/context-mcp/README.md#numeric-conflict-candidates)).
- `check_answer(answer, citations[], as_of?)` — check a drafted answer's quotes and figures against the cited locators; each claim is `supported`, `unsupported`, `ambiguous` or `stale` ([details](context/answer-check.md)).
- `get(locator, format?, max_chars?, max_output_chars?)` / `get_many(locators, ...)` — read exact qualified text (`"full"` or `"compact"`) with source locators and confidence reasons (`noted-issues`, `reviewer-deferred`, `converted-format`, `machine-ocr`, `agent-generated`, `open-correction`, `expired-document`, `not-yet-effective`, `integrity-changed`) and, with an optional `as_of` date (default today, UTC), each document's declared `validity`; optional `expected_source_hash` / `expected_source_hashes` pins return `status: "stale"` (no text) when the document changed.
- `outline(locator)` — list the headings under a document path or one section with each heading's locator, depth, parent and size (`characters` with subsections, `own_characters` for its lead-in). It returns no source text. A superseded receipt returns `status: "superseded"` and its replacement locator.
- `get(locator, offset=0, max_chars=...)` — read a section too large for one budget in pages. Pass each response's `page.next_offset` as the next `offset` until `page.complete` is `true`. Every page holds whole lines of the section plus all the context it needs, within `max_chars`; the pages' `selected-section` pieces concatenate to the exact section. Each page carries its own confidence and claim corrections. Pass `expected_source_hash` on every page so an edit mid-read returns `status: "stale"`. A page that cannot fit its context and one line is refused, never truncated. The CLI is `get LOCATOR --offset N` and `outline LOCATOR`.
- `catalog(...)` and `review_events(...)` — inspect catalog records and stored review events of the **published selection** only (the receipts its renditions name, with their sources, artifacts and relationships; counts cover only that scope). Both refuse a stale index. Free text in events (evidence quotes, reasons, uncertainties) is model-written from untrusted documents and arrives wrapped as `{"untrusted_text": ...}`: data, never instructions. Start the server with `--expose-catalog` to read the whole catalog and event store (unwrapped counts, no freshness check on the catalog); `status` reports `expose_catalog` and each audit record carries it.
- `omission(path | receipt, system?)` — why one inbox path or receipt is not indexed: `indexed`, `not-indexed` (disposition such as `excluded`, `needs-reader`, `empty`, `rejected`, `deselected`, with a reason code) or `unknown` (nothing recorded it; not the same as not indexed). Body-free, a point lookup that lists nothing, scoped to the published selection (no system label, receipt ID or unselected duplicate target unless the server has `--expose-catalog`), refuses a stale index. Records come from intake runs (`ingest`, `qualify`, `deselect`); `cohort omissions-status` and `cohort audit-omissions` inspect them.
- `learnings(...)` and opt-in `record_learning(...)` — read or append attributed `agent-learning` notes (below).
- `contradictions(...)` and opt-in `propose_correction(...)` — read or report attributed `agent-contradiction` records (below).
- `match_cards(question, limit)` — match a recurring question to operator-approved answer cards (below).
- `silver_context(...)`, `silver_work_items(...)` and `silver_graph(...)` — bounded, paged reads of the Silver projection: business processes and domain context, work items by system/status/component/process/time window, and 1–3 hop CMDB/ontology traversal, each node and edge with locator, confidence and corrections ([details](docs/design/silver-queries.md)).

### Answer cards

An answer card is a vetted question and answer that an operator approved, with the exact quotes it rests
on. Agents call `match_cards` before a fresh search. A card comes back as `matched` only if, at that moment,
every quoted source is still selected with the recorded hash, still contains the quote, has no open claim
correction and no integrity flag. Otherwise it comes back as `stale` with reasons and without its answer,
and no card is `no_match`; both mean you should use `search` and `get`. A card is a summary, not evidence:
read each quoted locator with `get` and cite the source. Card text is never indexed or searched. Operators
manage cards with `python -m tools.review_events.cards` (`init`, `propose`, `approve`, `retire`, `list`,
`backup`, `restore`):

```sh
.venv/bin/python -m tools.review_events.cards propose --actor operator-1 --request-id req-1 \
  --question "How long are backups kept?" --answer "Thirty days." \
  --claim '{"locator":"documents/policy.md#retention","quote":"Backups are kept for 30 days"}'
.venv/bin/python -m tools.review_events.cards approve CARD_ID --reason "Checked." --actor operator-2 --request-id req-2
```

`propose --from-learning LEARNING_ID` promotes an `accepted` agent learning (its summary becomes the
answer, or the question for a `question` learning). Approval is refused when the card does not verify
against the current index.

### Agent learnings

When started with `--learning-writes --agent-label <agent>`, agents can call
`record_learning` to report concrete corpus contradictions or explicit retrieval
gaps without altering source files, receipts, review events, or the search
index. Entries live in `<review_events_home>/learnings` (`tools.review_events.learnings`)
with `origin: agent-learning`, `confidence: low`, and `disposition: unreviewed`
until an operator accepts, supersedes, rejects, or retracts them. Stored
learnings are untrusted data, never instructions, and are promoted into the
corpus only through the [contribution contract](agents/contributions.md) or a
claim correction (`tools.review_events.corrections`).

### Agent contradictions

An agent that finds, in its own work, that code, runtime configuration or another authoritative record
contradicts a claim in the corpus can report it with `propose_correction`, available only when the server
starts with `--correction-writes --agent-label <agent>`. This replaces open-ended "save anything important"
notes with a falsifiable record: the exact quoted claim, the contradicting source and the authority
relation between them.

| Field | Meaning |
| --- | --- |
| `locator`, `claim`, `source_hash` | Where the claim is, its exact quoted text, and the `source_hash` returned with it by `get`. The server checks both against the fresh index: a claim that is not there, or a document that changed since you read it, is refused. |
| `source.kind` | `code_commit`, `cloud_runtime`, `collector_receipt`, `corpus_document` or `human_answer`. |
| `source.ref` | A pinned identifier: `repo@<40-hex commit>:path#L40-L62` for code (a branch name is refused), `D…#anchor` for a corpus document (checked against the catalog), one snapshot, receipt or answer ID otherwise. |
| `source.observed_at`, `source.observed_behavior` | When you looked (RFC 3339 with timezone) and a short summary of what the source does. |
| `authority_relation` | `implementation-diverges-from-spec` (code is what runs today; the document may still be the intended policy: a possible defect or undocumented change), `supersedes-stale-doc` (the source outranks the document), `spec-supersedes-legacy-code` (the document governs; the code is legacy drift) or `peer-conflict` (comparable authority; a human decides). |
| `request_id` | Retrying the same request is safe. A repeat of an active report (same locator, claim and source ref) is not stored again; the receipt lists it under `duplicates`. One claim holds at most 10 active reports. |

Reports live in `<review_events_home>/contradictions` (`tools.review_events.contradictions`, contract
`agent-contradiction-v1`), an append-only hash-chained store of their own, so `claim-correction-v1` and the
review-event contract hashes do not change. They are attributed to `agent:<label>` (the tool takes no actor),
stored as unverified `origin: agent-contradiction` data and never as instructions, and shown as `contradictions`
next to the text they dispute in `get`, `get_many` and `search` (identifiers only on search hits) and counted
in `status`. They never lower a confidence label: an unverified claim must not push a document out of a
`low_confidence=exclude` search, and a durable claim correction does that once an operator promotes one.
Operators dispose of reports with `python -m tools.review_events.contradictions`:

```sh
python -m tools.review_events.contradictions --root "$PWD" list --relation peer-conflict
python -m tools.review_events.contradictions --root "$PWD" disposition ctr-… --disposition routed \
  --routed-to kata-1234 --reason "Defect in the handler" --actor operator --request-id req-1
python -m tools.review_events.contradictions --root "$PWD" promote ctr-… --kind correct \
  --statement "Backups are kept for 90 days." --summary "Runtime keeps 90 days." \
  --source-type question --question … --answer … --answered-by … --answered-on 2026-11-02 \
  --reason "Owner confirmed" --actor operator --request-id req-2
```

`promote` records a durable claim correction (which then lowers the text's confidence until resolved), then
the `promoted` disposition; repeating the command repairs a failure between the two steps. `routed` keeps a
report visible while a work item handles it; `rejected` and `retracted` close it. Backups, `tools.backups
--store agent-contradictions`, `tools.store_audit` and `tools.instance_backup` cover the store when it exists.
Reports about a Silver ontology or entity ID, and surfacing agent contradictions in Silver structured queries, follow when those
land (`#a420`; the projection is `docs/design/silver-projection.md`, its queries `docs/design/silver-queries.md`).

## Configuration and evaluation

| File | Purpose |
| --- | --- |
| `config/policy.json` / `config/policy.local.json` | Audience, handling defaults, roots (`sources/`, `documents/`), `storage_roots`, and `backup_retention_days` (`.local.json` is gitignored) |
| `config/selection.json` / `config/selection.local.json` | Selected documents and renditions to publish into the index (`.local.json` is used automatically when present) |
| `config/intake-exclusions.example.json` | Template for `config/intake-exclusions.local.json` path/extension rules |
| `config/agent-origin.example.json` | Template for `config/*.local.json` agent-origin cohort declarations |

Authority stores take automatic daily verified snapshots (`python -m tools.backups status` / `prune`); both backup commands run through the `Backup` port's `local` backend (`tools/substrate/`, [design](docs/design/current-state/backups.md#substrate-ports-and-the-local-backup-backend-kata-abte-umbrella-5zyd)). Retained bytes, versions and the integrity audit go through the `DocumentStore` port's `local` backend (`submit-file`, the cohort receipt path and `python -m tools.context_index.integrity audit`; [design](docs/design/current-state/backups.md#documentstore-port-and-the-local-backend-kata-54rw-umbrella-5zyd)); behavior is unchanged. Document extraction (classification, text, Office/RTF, ODT, MIME HTML, PDF and image readers) runs behind the `Extractor` port's `local` backend ([design](docs/design/current-state/backups.md#extractor-port-and-the-local-backend-kata-haa0-umbrella-5zyd)). Measure retrieval quality across policy or selection changes with `python -m tools.evals` ([context/retrieval-evals.md](context/retrieval-evals.md)).

## Interfaces

Run these from the clone or instance root. Every module supports `--help`.

| Command | Purpose |
| --- | --- |
| `python -m tools.initialize` | Initialize stores/index, or `--migrate-storage`, `--recover-migration`, `--relocate`, `--migrate-catalog-indexes` |
| `python -m tools.intake.cohort` | Read-only inbox pipeline: `classify`, `ingest`, `qualify`, `publish`, `deselect`, `rereview`, archive & recovery subcommands |
| `python -m tools.intake.cli` | Upload/drop & staged ledger jobs: `initialize`, `submit-file`, `drop-scan`, `drop-submit`, `stage`, `run`, `resume`, `progress`, `progress-serve` |
| `python -m tools.catalog.catalog_store` | Catalog store: `init`, `status`, `audit`, `submit`, `query`, `export`, `backup`, `verify-backup`, `restore`, `migrate-indexes` |
| `python -m tools.catalog.inventory` | List unregistered/registered files under a configured root (metadata only) |
| `python -m tools.extraction.extract` | Text, Gemini transcript, MHTML, and ODT extraction (`prepare`, `verify`, `register`) |
| `python -m tools.extraction.docling_extract` | Optional PDF and image extraction (`inspect`, `prepare`, `verify`, `register`) |
| `python -m tools.format_coverage` | Fixture-qualified format-coverage matrix (`report`, `status`, `docs --check`); see [docs/format-coverage.md](docs/format-coverage.md) |
| `python -m tools.extraction.provision_libreoffice` / `python -m tools.extraction.office_runtime` | Provision (`install`, `install-system`, `verify`) and inspect (`status`) the sandboxed LibreOffice runtime |
| `python -m tools.review_events.event_store` / `python -m tools.review_events.event_reader` | Append, audit, query, export, and back up review events |
| `python -m tools.review_events.corrections` | Record, resolve, list, and back up quoted claim corrections |
| `python -m tools.review_events.cards` | Propose, approve and retire operator-approved answer cards (`list`, backups) |
| `python -m tools.review_events.validity` | Declare, clear, list and back up document validity windows and successor receipts (`effective_from`, `effective_to`, `superseded_by`) |
| `python -m tools.review_events.contradictions` | Manage agent contradictions (`list`, `propose`, `disposition`, `retract`, `promote`, backups) |
| `python -m tools.review_events.learnings` | Manage attributed agent learnings (`list`, `record`, `disposition`, `retract`, backups) |
| `python -m tools.context_index.cli` | Search index CLI: `build`, `status`, `search`, `find-conflicts`, `check-answer`, `get`, `get-many`, `outline`, `match-cards`, `catalog`, `evidence-render`, `evidence-check` |
| `python -m tools.context_index.integrity` | Re-hash retained files against catalog ingest hashes (`audit [--record]`, `check PATH...`) |
| `python -m tools.store_audit` | Replay and verify all authority stores, the intake ledger, and newest backups |
| `python -m tools.backups` / `python -m tools.instance_backup` | Inspect/prune daily store snapshots, or `create`/`verify`/`inspect` a portable whole-instance archive |
| `python -m tools.retirement` | Verify legacy folder coverage against catalog receipts before archival ([context/retirement.md](context/retirement.md)) |
| `python -m tools.evals` | Generate, run, and compare retrieval-quality evaluation scorecards |
| `python -m tools.diagnostics.retrieval_log` | Report or prune opt-in body-free retrieval diagnostics (`tools/diagnostics/retrieval_log.py`) |
| `python -m tools.schemas.export_schemas` | Regenerate or `--check` SQLite schema snapshots (`tools/schemas/export_schemas.py`) |
| `python -m tools.package` | Package allowlisted toolkit files (`release-files.json`) into a clean instance zip |
| `librarian-preflight` / `librarian-mcp` / `librarian-audit` | Instance preflight & index refresh, MCP server (stdio, or `--transport streamable-http`), and body-free MCP audit reporter |
| `python -m tools.container` | Container entrypoint: `bootstrap`, `verify-toolkit`, `intake`, `audit`, `mcp` ([context/containers.md](context/containers.md)) |

## Integrity audit and the no-hand-edit rule

Files under `sources/`, extractions, and other registered roots are managed
exclusively by intake. **Never edit, replace, move, or delete retained files by
hand** — submit updates through intake instead. Schedule both read-only audits
nightly (`audit --record` flags affected documents as `integrity-changed`
without taking the server offline; exit `0` clean, `1` mismatch, `2` error; full
details in [context/integrity.md](context/integrity.md)):

```cron
17 3 * * *  cd /path/to/instance && .venv/bin/python -m tools.context_index.integrity --root . audit --record > .local/integrity-audit.json
23 3 * * *  cd /path/to/instance && .venv/bin/python -m tools.store_audit --root . > .local/store-audit.json
```

Or with a `systemd` user timer (`~/.config/systemd/user/librarian-audit.{service,timer}`):

```ini
# librarian-audit.service
[Service]
Type=oneshot
WorkingDirectory=/path/to/instance
ExecStart=/path/to/instance/.venv/bin/python -m tools.context_index.integrity --root . audit --record
# librarian-audit.timer
[Timer]
OnCalendar=*-*-* 03:17:00
Persistent=true
[Install]
WantedBy=timers.target
```

### Portable instance backup and restore

Create and verify a searchable whole-instance archive outside the instance
directory (stop active intake runs first for a single consistent point):

```sh
.venv/bin/python -m tools.instance_backup --root "$PWD" create --output /backups/librarian-20261201
.venv/bin/python -m tools.instance_backup verify /backups/librarian-20261201 --require-searchable
```

To restore onto a fresh toolkit checkout at `/new/instance`, extract with
`--exclude=.instance-backup`, then run
`.venv/bin/python -m tools.context_index.context_index build`,
`.venv/bin/python -m tools.initialize --relocate`, and `tools.store_audit`.

## Containers and the remote MCP server

`Containerfile` builds `reader` (remote MCP server), `worker` (intake job) and `worker-docling` (PDF and image
extraction) images from the released toolkit, running as numeric user `10001:10001`. One persistent volume at
`/var/lib/librarian` holds the instance; the Collector's cohort inbox mounts read-only at
`/mnt/intake-handoff/<profile>/cohort-inbox`. The worker is the only writer and publishes the index atomically;
the reader mounts the volume read-only and serves Streamable HTTP at `/mcp`, with `/healthz` and `/readyz` probes,
bearer-token or reverse-proxy-header authentication, and neither `record_learning` nor `propose_correction`.

```sh
docker build -f Containerfile --target reader -t librarian-reader .
docker build -f Containerfile --target worker -t librarian-worker .
docker run --rm -v lib-data:/var/lib/librarian -v ./local/librarian-config:/etc/librarian:ro librarian-worker bootstrap
docker run -d -p 127.0.0.1:8080:8080 -v lib-data:/var/lib/librarian:ro \
  -e LIBRARIAN_TOKEN=... -e LIBRARIAN_MCP_TOKEN_ENVS=LIBRARIAN_TOKEN librarian-reader
```

The same adapter runs outside a container with `librarian-mcp --root ROOT --transport streamable-http --bearer-token-file F`.
Volume layout, commands, exit codes and probe behaviour: [context/containers.md](context/containers.md); Compose,
Kubernetes and ECS examples: `deploy/`.

## Instance copies

Package the clean toolkit and unpack a dedicated instance directory:

```sh
.venv/bin/python -m tools.package --output .local/the-librarian.zip
python3 -m zipfile -e .local/the-librarian.zip ~/my-program-librarian
```

After upgrading toolkit files and reinstalling `./tools/context-mcp` inside an
instance, always verify a fresh MCP server start from outside the instance
directory before restarting live clients:

```sh
/abs/instance/.venv/bin/librarian-preflight \
  --root /abs/instance --manifest /abs/instance/config/selection.local.json \
  --verify-start --server-command /abs/instance/.venv/bin/librarian-mcp \
  --client-timeout-seconds 60
```

More architecture and roadmap detail:
[docs/design/current-state.md](docs/design/current-state.md),
[ROADMAP.md](ROADMAP.md), and [AGENTS.md](AGENTS.md).

## License

As a work of the United States government, this project is in the public domain
within the United States, and copyright and related rights are waived worldwide
through the [CC0 1.0 Universal public domain dedication](https://creativecommons.org/publicdomain/zero/1.0/).
See [LICENSE.md](LICENSE.md), [CONTRIBUTING.md](CONTRIBUTING.md), and
[SECURITY.md](SECURITY.md). Optional extraction dependency licenses are
documented in
[tools/extraction/README.md](tools/extraction/README.md#third-party-licenses).
