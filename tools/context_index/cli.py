#!/usr/bin/env python3
"""Command-line adapter for the derived context index."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from tools.context_index.context_index import (
    IndexError_, LOW_CONFIDENCE, engine_fingerprint, envelope, fail,
    load_catalog, load_compaction, load_event_reader, no_symlinks, publication_lock, readonly, search,
)
from tools.context_index import index_counts, lookup_indexes, snapshot as published
from tools.context_index import (
    answer_check, cards, conflicts, contradictions, corrections, evidence, flags as integrity_flags, questions,
    validity as document_validity,
)
from tools.context_index.packets import (
    render_result, validate_expected_hashes, validate_many_limits, validate_source_hash,
)
from tools.hybrid import wiring as hybrid_wiring
from tools.substrate import registry
from tools.substrate.one_per_document import OnePerDocument
from tools.substrate.errors import RetrieverFailure

RETRIEVER_COMMANDS = frozenset({"search", "get", "get-many", "outline"})  # served by the Retriever port
MAX_OUTPUT_COMMANDS = frozenset({"get", "get-many", "outline", "find-conflicts", "check-answer", "corrections"})
_AS_OF_HELP = ("Evaluate declared document validity windows on this date (default: today, UTC); "
               "expired and not-yet-effective text is marked low confidence, never hidden")


def _add_as_of(parser):
    parser.add_argument("--as-of", metavar="YYYY-MM-DD", help=_AS_OF_HELP)


def _add_retrieval_parsers(commands):
    state = commands.add_parser("status", help="Readiness and freshness; cheap, so it is safe to poll")
    state.add_argument("--statistics", action="store_true",
                       help="Also report exact document, section and confidence-reason counts of the published "
                            "snapshot; scans every section, so it is slow on a large index")
    _add_as_of(state)
    find = commands.add_parser("search")
    find.add_argument("query")
    find.add_argument("--limit", type=int, default=5)
    find.add_argument("--path")
    find.add_argument("--low-confidence", choices=LOW_CONFIDENCE, default="include",
                      help="Keep low-confidence hits in rank order (include, default), rank them "
                           "after normal hits (last) or leave them out and count them (exclude)")
    find.add_argument("--mode", choices=("lexical", "hybrid"),
                      help="lexical (default unless the instance's embedding config says hybrid) or hybrid: BM25 "
                           "fused with passage-embedding similarity; refused, never downgraded, when vectors are "
                           "not ready")
    _add_as_of(find)
    conflict = commands.add_parser(
        "find-conflicts", help="Candidate numeric disagreements (money, percentages, durations, dates) "
                               "among the literal search hits for a query; read-only, no model")
    conflict.add_argument("query")
    conflict.add_argument("--limit", type=int, default=conflicts.MAX_HITS,
                          help=f"Search hits examined, at most {conflicts.MAX_HITS} (default {conflicts.MAX_HITS})")
    conflict.add_argument("--path")
    conflict.add_argument("--max-output-chars", type=int,
                          help="Limit the complete serialized response, including its final newline")
    answer_check.add_parser(commands)
    listed = commands.add_parser(
        "corrections", help="List recorded claim corrections with each claim's current drift; read-only, "
                            "refuses a stale index")
    listed.add_argument("--locator")
    listed.add_argument("--path")
    listed.add_argument("--status", choices=("open", "resolved", "all"), default="all")
    listed.add_argument("--after", type=int, default=0)
    listed.add_argument("--limit", type=int, default=25)
    listed.add_argument("--max-output-chars", type=int,
                        help="Limit the complete serialized response, including its final newline")
    get = commands.add_parser("get")
    get.add_argument("locator")
    get.add_argument("--max-chars", type=int, default=30000)
    get.add_argument("--format", choices=("full", "compact"), default="full",
                     help="Compact shares document metadata and omits only the navigation inventory")
    get.add_argument("--max-output-chars", type=int,
                     help="Limit the complete serialized get response, including its final newline")
    get.add_argument("--offset", type=int,
                     help="Read one page of the requested text, starting at this character offset (0 for the "
                          "first page; then each page's page.next_offset). --max-chars bounds each page "
                          "including its required context; page.complete says when the text is finished")
    get.add_argument("--expected-source-hash",
                     help="Pin the locator's document to this SHA-256 source hash; a mismatch returns "
                          "status stale with the current hash and no text")
    heads = commands.add_parser("outline", help="List the headings under a document or section with locators and sizes")
    heads.add_argument("locator")
    heads.add_argument("--max-output-chars", type=int,
                       help="Limit the complete serialized outline, including its final newline")
    _add_as_of(get)
    many = commands.add_parser("get-many", help="Retrieve 1..10 complete packets sharing exact source spans")
    many.add_argument("locators", nargs="*")
    many.add_argument("--max-chars", type=int, default=30000,
                      help="Combined unique exact-span source-character budget (default: 30000)")
    many.add_argument("--format", choices=("full", "compact"), default="compact",
                      help="Compact omits only each packet's navigation inventory (default: compact)")
    many.add_argument("--max-output-chars", type=int, default=60000,
                      help="Complete serialized response budget including newline (default: 60000)")
    many.add_argument("--expected-source-hash", action="append", default=[], metavar="LOCATOR=HASH",
                      help="Pin a requested locator (as given) to a SHA-256 source hash; repeatable. "
                           "A mismatch returns that request as status stale with no text")
    _add_as_of(many)


def _add_metadata_parsers(commands):
    cards_command = commands.add_parser(
        "match-cards", help="Match a question to operator-approved answer cards, re-verified against the index")
    cards_command.add_argument("question")
    cards_command.add_argument("--limit", type=int, default=cards.MAX_LIMIT)
    render = commands.add_parser(
        "evidence-render", help="Print a cited, version-bound evidence block for a Kata issue or comment")
    render.add_argument("locators", nargs="*")
    render.add_argument("--max-chars", type=int, default=20000,
                        help="Combined quoted-character budget; a quote is never truncated (default: 20000)")
    recheck = commands.add_parser(
        "evidence-check", help="Report whether each evidence block in a file or standard input is still current")
    recheck.add_argument("file", nargs="?", type=Path, help="Text holding evidence lines (default: standard input)")
    recheck.add_argument("--strict", action="store_true",
                         help=f"Exit {evidence.NOT_CURRENT_EXIT} when any item is not current")
    catalog = commands.add_parser("catalog", help="Query live metadata without requiring a document index")
    for option in ("kind", "receipt", "source", "path", "coverage", "audience", "after", "expected-state"):
        catalog.add_argument("--" + option)
    catalog.add_argument("--limit", type=int, default=25)
    catalog.add_argument("--summary", action="store_true",
                         help="Return aggregate counts (kind, coverage, source) instead of records")
    catalog.add_argument("--max-chars", type=int, default=60000)
    catalog.add_argument("--format", choices=("full", "compact"), default="full")
    catalog.add_argument("--selected", action="store_true",
                         help="Limit records and counts to the published selection and refuse a stale index")
    events = commands.add_parser(
        "review-events", help="Query review events for the published selection; refuses a stale index")
    for option in ("receipt", "source", "outcome", "content", "unit", "origin", "scope", "expected-state"):
        events.add_argument("--" + option, dest=option.replace("-", "_"))
    events.add_argument("--include-history", action="store_true")
    events.add_argument("--limit", type=int, default=10)
    events.add_argument("--after", type=int, default=0)
    events.add_argument("--max-chars", type=int, default=60000)
    omission = commands.add_parser(
        "omission", help="Why an inbox path or a receipt is not indexed (body-free; point lookup, never a list)")
    omission.add_argument("--path", help="inbox-relative path")
    omission.add_argument("--receipt", help="receipt ID, e.g. D12")
    omission.add_argument("--system", help="narrow a path to one cohort label")
    omission.add_argument("--expose", action="store_true",
                          help="also return system, receipt, ledger state and un-selected duplicate targets")


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--db", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build")
    _add_retrieval_parsers(commands)
    _add_metadata_parsers(commands)
    return parser.parse_args(argv)


def _resolve_index_paths(root, args):
    manifest, config, manifest_hash, db = published.resolve(root, args.manifest, args.db)
    if db == no_symlinks(manifest):
        fail("Database output cannot overwrite the manifest")
    return manifest, config, manifest_hash, db


class Selection(published.Reader):
    """The receipts the published selection names (not the live manifest's), read from the snapshot.

    Pending additions do not refuse; a whole-index change does. ``recheck`` refuses the result if the
    snapshot (what is published, pending or stale) changed while it was assembled, as ``get`` does.
    """

    def __init__(self, root, args):
        manifest, live, manifest_hash, db = _resolve_index_paths(root, args)
        super().__init__(root, manifest, db, live, manifest_hash)
        self.args = args
        self.begin()
        self.config = self.state.config
        # A rendition the snapshot marks stale (changed, deselected, superseded) is not served as current:
        # its receipt stays out of selected reads and the omission lookup never counts it as indexed.
        self.renditions = [item for item in self.config.get("renditions", [])
                           if item["path"] not in self.state.stale]
        self.receipts = sorted({item["receipt_id"] for item in self.renditions})


def scoped_state(result):
    """Reduce a scoped result's state to its pagination token: counts would describe unselected records."""
    result["state"] = {"state_token": result["state"]["state_token"], "scope": "published-selection"}
    return result


def review_events(root, args):
    selection = Selection(root, args)
    reader = load_event_reader()
    snapshot = reader.read_snapshot(root)
    options = {key: getattr(args, key) for key in (
        "outcome", "content", "unit", "origin", "scope", "include_history", "limit", "after",
        "expected_state", "max_chars")}
    packet = snapshot.query(receipt_id=args.receipt, source_id=args.source,
                            within_receipts=selection.receipts, **options)
    selection.recheck()
    # The budget covers the complete response, including the snapshot fields added after the query.
    return reader.bounded(reader.json_output(selection.stamp(packet)), args.max_chars)


def expected_hashes(pins, locators):
    """Parse repeated ``LOCATOR=HASH`` pins; a locator may itself contain ``=``, a hash never does."""
    result = {}
    for pin in pins:
        locator, separator, value = pin.rpartition("=")
        if not separator or not locator:
            fail(f"--expected-source-hash must be LOCATOR=HASH: {pin}")
        if locator in result:
            fail(f"--expected-source-hash names a locator more than once: {locator}")
        result[locator] = value
    validate_expected_hashes(locators, result)
    return result


def read_evidence_input(path):
    with (sys.stdin if path is None else open(path, encoding="utf-8")) as stream:
        text = stream.read(evidence.INPUT_LIMIT + 1)
    if len(text) > evidence.INPUT_LIMIT:
        fail(f"Evidence input exceeds {evidence.INPUT_LIMIT} characters")
    return text


def _preflight_inputs(args):
    if args.command == "get-many":
        validate_many_limits(args.locators, args.max_chars, args.max_output_chars)
        return {"pins": expected_hashes(args.expected_source_hash, args.locators)}
    if args.command == "get" and args.expected_source_hash is not None:
        validate_source_hash(args.expected_source_hash)
    elif args.command == "evidence-check":
        return {"evidence_text": read_evidence_input(args.file)}
    elif args.command == "check-answer":
        answer_text, citations = answer_check.read_inputs(args)
        return {"answer_text": answer_text, "citations": citations}
    return {}


def _run_omission(root, args):
    from tools import omission_lookup
    selection = Selection(root, args)
    result = omission_lookup.lookup(root, renditions=selection.renditions, path=args.path,
                                    receipt=args.receipt, system=args.system, expose=args.expose)
    selection.recheck()
    sys.stdout.write(render_result(selection.stamp(result)))
    return 0


def _run_catalog(root, args):
    fingerprint = engine_fingerprint()
    catalog = load_catalog()
    selection = Selection(root, args) if args.selected else None
    scope = {} if selection is None else {"within_receipts": selection.receipts}
    if args.summary:
        result = catalog.summarize_records(root, expected_state=args.expected_state,
                                           limit=args.limit, **scope)
    else:
        options = {key: getattr(args, key) for key in (
            "kind", "receipt", "source", "path", "coverage", "audience", "after", "limit",
            "expected_state")}
        result = catalog.read_records(root, **options, **scope)
    if selection is not None:
        selection.recheck()
        scoped_state(selection.stamp(result))
    compact = args.format == "compact" and not args.summary
    if compact:
        result = load_compaction().compact_catalog(result)
    output = render_result(result, compact=compact)
    if engine_fingerprint() != fingerprint:
        fail("Catalog presentation code changed during read; retry")
    if args.max_chars < 1 or len(output) > args.max_chars:
        fail("Complete catalog output exceeds budget; no fields were truncated")
    sys.stdout.write(output)
    return 0


def _status_packet(connection, root, db, state, as_of, statistics=False):
    """Readiness and freshness. By default no section is read: ``documents`` and the confidence levels come
    from per-document rows and ``statistics`` says what was left out. ``statistics`` adds the exact reporting
    counts (``sections``, ``confidence.low_reasons``) of the very snapshot this connection holds."""
    registry.configured("retriever", root)  # a leftover docbank choice is refused here as in search
    superseded_count = connection.execute("SELECT count(*) FROM superseded_receipts").fetchone()[0]
    counts = index_counts.statistics(connection) if statistics else index_counts.readiness(connection)
    report = ({"included": True, "basis": "published snapshot", "index_published_at": state.published_at}
              if statistics else
              {"included": False, "omitted": ["sections", "confidence.low_reasons"],
               "request": "status --statistics (MCP: status statistics=true); scans every section"})
    return envelope(root=root, command="status", fresh=True, database=str(db), **counts, statistics=report,
                    superseded_receipts=superseded_count,
                    claim_corrections=corrections.summary(connection, corrections.load(root)),
                    validity=document_validity.read(connection, root, as_of).summary(connection),
                    agent_contradictions=contradictions.summary(connection, contradictions.load(root)),
                    open_questions=questions.summary(connection, questions.load(root)),
                    integrity=integrity_flags.load(connection).summary(),
                    stale_documents=len(state.stale), stale_paths=state.listed())


def _retriever(connection, root, db, state, args):
    """The instance's Retriever: the local one (``registry.configured`` refuses a leftover docbank setting)."""
    registry.configured("retriever", root)
    return registry.retriever("local", connection=connection, root=root, config=state.config,
                              as_of=getattr(args, "as_of", None))


def _dispatch_query(connection, root, db, state, args, preflight):
    retriever = _retriever(connection, root, db, state, args) if args.command in RETRIEVER_COMMANDS else None
    command = args.command
    if command == "status":
        packet = _status_packet(connection, root, db, state, args.as_of, args.statistics)
        return {**packet, **({"hybrid": block} if (block := hybrid_wiring.status(connection, root, db)) else {})}
    if command == "search":
        grouped = OnePerDocument(hybrid_wiring.wrap(retriever, root, db, args.mode, args.as_of))
        return hybrid_wiring.stamp(search(connection, args.query, args.limit, args.path, root=root,
                                          low_confidence=args.low_confidence, as_of=args.as_of,
                                          retriever=grouped), grouped)
    if command == "find-conflicts":
        return conflicts.find(connection, args.query, args.limit, args.path, root=root)
    if command == "check-answer":
        return answer_check.check(connection, preflight["answer_text"], preflight["citations"],
                                  root=root, as_of=args.as_of)
    if command == "corrections":
        return corrections.lookup(connection, corrections.load(root), locator=args.locator, path=args.path,
                                  status=args.status, limit=args.limit, after=args.after)
    if command == "get":
        return retriever.get(args.locator, max_chars=args.max_chars, format=args.format,
                             expected_source_hash=args.expected_source_hash, offset=args.offset)
    if command == "outline":
        return retriever.outline(args.locator)
    if command == "get-many":
        return retriever.get_many(args.locators, max_chars=args.max_chars, format=args.format,
                                  expected_source_hashes=preflight["pins"])
    if command == "evidence-render":
        return evidence.render(connection, args.locators, args.max_chars, root=root)
    return evidence.check(connection, preflight["evidence_text"], root=root)


def _report_stale(root, args, db, connection, state):
    """``status`` prints its stale report before the refusal; every other command only refuses."""
    if args.command == "status":
        print(json.dumps(envelope(root=root, command="status", fresh=False, reasons=state.reasons,
                                  database=str(db), **index_counts.readiness(connection)), ensure_ascii=False))


def _run_index_command(root, args, preflight):
    manifest, config, manifest_hash, db = _resolve_index_paths(root, args)
    if args.command == "build":
        with publication_lock(db):
            result = lookup_indexes.publish(root, manifest, db, config, manifest_hash)
    else:
        reader = published.Reader(root, manifest, db, config, manifest_hash)
        with closing(readonly(db)) as connection:
            reader.connection = connection
            state = reader.begin(before_refusal=lambda refused: _report_stale(
                root, args, db, connection, refused))
            result = _dispatch_query(connection, root, db, state, args, preflight)
            reader.recheck()  # refuse a result if the inputs changed while assembling it
            if args.command != "evidence-render":
                reader.stamp(result)
    if args.command == "evidence-render":
        sys.stdout.write(result)
        return 0
    sys.stdout.write(render_result(
        result, compact=args.command in ("get", "get-many") and args.format == "compact",
        max_output_chars=args.max_output_chars if args.command in MAX_OUTPUT_COMMANDS else None,
    ))
    if args.command == "evidence-check" and args.strict and set(result["states"]) != {"current"}:
        return evidence.NOT_CURRENT_EXIT
    return 0


def main(argv=None):
    try:
        args = arguments(argv)
        preflight = _preflight_inputs(args)
        root = no_symlinks(args.root)
        if not root.is_dir():
            fail(f"Corpus root is not a directory: {root}")
        if args.command == "review-events":
            sys.stdout.write(review_events(root, args))
            return 0
        if args.command == "match-cards":
            sys.stdout.write(render_result(cards.match(root, args.question, args.limit, args.manifest, args.db)))
            return 0
        if args.command == "omission":
            return _run_omission(root, args)
        if args.command == "catalog":
            return _run_catalog(root, args)
        return _run_index_command(root, args, preflight)
    except (IndexError_, RetrieverFailure, OSError, UnicodeError, ValueError, sqlite3.Error) as error:
        print(f"context-index: {error}", file=sys.stderr)
        return 1



if __name__ == "__main__":
    sys.exit(main())
