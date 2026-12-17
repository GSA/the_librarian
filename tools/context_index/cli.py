#!/usr/bin/env python3
"""Command-line adapter for the derived context index."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from tools import policy
from tools.context_index.context_index import (
    IndexError_, LOW_CONFIDENCE, build, count_index, engine_fingerprint, envelope, fail,
    load_catalog, load_compaction, load_event_reader, load_manifest, no_symlinks, open_index, publication_lock,
    search, validate_db_path,
)
from tools.context_index import snapshot as published
from tools.context_index import (
    answer_check, cards, conflicts, contradictions, corrections, evidence, flags as integrity_flags, validity as document_validity,
)
from tools.context_index.packets import (
    render_result, validate_expected_hashes, validate_many_limits, validate_source_hash,
)
from tools.substrate import registry
from tools.substrate.errors import RetrieverFailure

RETRIEVER_COMMANDS = frozenset({"search", "get", "get-many", "outline"})  # served by the Retriever port


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--db", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build")
    state = commands.add_parser("status")
    state.add_argument("--as-of", metavar="YYYY-MM-DD",
                       help="Evaluate declared document validity windows on this date (default: today, UTC); "
                            "expired and not-yet-effective text is marked low confidence, never hidden")
    find = commands.add_parser("search")
    find.add_argument("query")
    find.add_argument("--limit", type=int, default=5)
    find.add_argument("--path")
    find.add_argument("--low-confidence", choices=LOW_CONFIDENCE, default="include",
                      help="Keep low-confidence hits in rank order (include, default), rank them "
                           "after normal hits (last) or leave them out and count them (exclude)")
    find.add_argument("--as-of", metavar="YYYY-MM-DD",
                      help="Evaluate declared document validity windows on this date (default: today, UTC); "
                           "expired and not-yet-effective text is marked low confidence, never hidden")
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
    get.add_argument("--as-of", metavar="YYYY-MM-DD",
                     help="Evaluate declared document validity windows on this date (default: today, UTC); "
                          "expired and not-yet-effective text is marked low confidence, never hidden")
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
    many.add_argument("--as-of", metavar="YYYY-MM-DD",
                      help="Evaluate declared document validity windows on this date (default: today, UTC); "
                           "expired and not-yet-effective text is marked low confidence, never hidden")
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
    return parser.parse_args(argv)


class Selection:
    """The receipts the published selection names (not the live manifest's), read from the snapshot.

    Pending additions do not refuse; a whole-index change does. ``recheck`` refuses the result if the
    snapshot (what is published, pending or stale) changed while it was assembled, as ``get`` does.
    """

    def __init__(self, root, args):
        self.root, self.args = root, args
        self.manifest = policy.selection_path(root, args.manifest)
        self.live, self.manifest_hash = load_manifest(self.manifest, root)
        default_db = root / policy.validate_instance_roots(root)["context_index_db"]
        self.db = validate_db_path(root, args.db or default_db)
        if self.db == no_symlinks(self.manifest):
            fail("Database output cannot overwrite the manifest")
        self.state = self._assess("Index is stale; run build. ")
        self.config = self.state.config
        # A rendition the snapshot marks stale (changed, deselected, superseded) is not served as current:
        # its receipt stays out of selected reads and the omission lookup never counts it as indexed.
        self.renditions = [item for item in self.config.get("renditions", [])
                           if item["path"] not in self.state.stale]
        self.receipts = sorted({item["receipt_id"] for item in self.renditions})

    def _assess(self, prefix):
        with open_index(self.root, self.manifest, self.db, self.live, self.manifest_hash,
                        reuse=True) as (connection, _):
            state = published.assess(connection, self.root, self.manifest, self.db, self.live,
                                     self.manifest_hash)
        if state.reasons:
            fail(prefix + "; ".join(state.reasons))
        return state

    def recheck(self):
        after = self._assess("Index became stale during read; run build. ")
        if (after.stale, after.pending, after.published_at) != (
                self.state.stale, self.state.pending, self.state.published_at):
            fail("Index became stale during read; run build. The published snapshot changed")

    def stamp(self, result):
        """``result`` with the snapshot's pending and published-at fields."""
        return published.stamp_stale(self.state.stamp(result), self.state)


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


def main(argv=None):
    try:
        args = arguments(argv)
        if args.command == "get-many":
            validate_many_limits(args.locators, args.max_chars, args.max_output_chars)
            pins = expected_hashes(args.expected_source_hash, args.locators)
        elif args.command == "get" and args.expected_source_hash is not None:
            validate_source_hash(args.expected_source_hash)
        elif args.command == "evidence-check":
            evidence_text = read_evidence_input(args.file)
        elif args.command == "check-answer":
            answer_text, citations = answer_check.read_inputs(args)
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
            from tools import omission_lookup
            selection = Selection(root, args)
            result = omission_lookup.lookup(root, renditions=selection.renditions, path=args.path,
                                            receipt=args.receipt, system=args.system, expose=args.expose)
            selection.recheck()
            sys.stdout.write(render_result(selection.stamp(result)))
            return 0
        if args.command == "catalog":
            fingerprint = engine_fingerprint()
            catalog = load_catalog()
            selection = Selection(root, args) if args.selected else None
            scope = {} if selection is None else {"within_receipts": selection.receipts}
            if args.summary:
                result = catalog.summarize_records(root, expected_state=args.expected_state,
                                                   limit=args.limit, **scope)
            else:
                result = catalog.read_records(root, **{key: getattr(args, key) for key in
                    ("kind", "receipt", "source", "path", "coverage", "audience", "after", "limit",
                     "expected_state")}, **scope)
            if selection is not None:
                selection.recheck()
                scoped_state(selection.stamp(result))
            if args.format == "compact" and not args.summary:
                result = load_compaction().compact_catalog(result)
            output = render_result(result, compact=args.format == "compact" and not args.summary)
            if engine_fingerprint() != fingerprint:
                fail("Catalog presentation code changed during read; retry")
            if args.max_chars < 1 or len(output) > args.max_chars:
                fail("Complete catalog output exceeds budget; no fields were truncated")
            sys.stdout.write(output)
            return 0
        manifest = policy.selection_path(root, args.manifest)
        config, manifest_hash = load_manifest(manifest, root)
        default_db = root / policy.validate_instance_roots(root)["context_index_db"]
        db = validate_db_path(root, args.db or default_db)
        if db == no_symlinks(manifest):
            fail("Database output cannot overwrite the manifest")
        if args.command == "build":
            with publication_lock(db):
                result = build(root, manifest, db, config, manifest_hash)
        else:
            with open_index(root, manifest, db, config, manifest_hash, reuse=True) as (connection, stale):
                state = published.assess(connection, root, manifest, db, config, manifest_hash)
                if state.reasons:
                    if args.command == "status":
                        print(json.dumps(envelope(root=root, command="status", fresh=False, reasons=state.reasons,
                                                  database=str(db), **count_index(connection)), ensure_ascii=False))
                    fail("Index is stale; run build. " + "; ".join(state.reasons))
                retriever = (registry.retriever("local", connection=connection, root=root, config=state.config,
                                                as_of=getattr(args, "as_of", None))
                             if args.command in RETRIEVER_COMMANDS else None)
                if args.command == "status":
                    superseded_count = connection.execute(
                        "SELECT count(*) FROM superseded_receipts").fetchone()[0]
                    result = envelope(root=root, command="status", fresh=True, database=str(db), **count_index(connection),
                                      superseded_receipts=superseded_count,
                                      claim_corrections=corrections.summary(connection, corrections.load(root)),
                                      validity=document_validity.read(connection, root, args.as_of).summary(connection),
                                      agent_contradictions=contradictions.summary(connection, contradictions.load(root)),
                                      integrity=integrity_flags.load(connection).summary(),
                                      stale_documents=len(state.stale),
                                      stale_paths=[{"path": path, "reason": reason}
                                                   for path, reason in sorted(state.stale.items())[:published.LISTED]])
                elif args.command == "search":
                    result = search(connection, args.query, args.limit, args.path, root=root,
                                    low_confidence=args.low_confidence, as_of=args.as_of,
                                    retriever=retriever)
                elif args.command == "find-conflicts":
                    result = conflicts.find(connection, args.query, args.limit, args.path, root=root)
                elif args.command == "check-answer":
                    result = answer_check.check(connection, answer_text, citations, root=root, as_of=args.as_of)
                elif args.command == "get":
                    result = retriever.get(args.locator, max_chars=args.max_chars, format=args.format,
                                           expected_source_hash=args.expected_source_hash, offset=args.offset)
                elif args.command == "outline":
                    result = retriever.outline(args.locator)
                elif args.command == "get-many":
                    result = retriever.get_many(args.locators, max_chars=args.max_chars, format=args.format,
                                                expected_source_hashes=pins)
                elif args.command == "evidence-render":
                    result = evidence.render(connection, args.locators, args.max_chars, root=root)
                elif args.command == "evidence-check":
                    result = evidence.check(connection, evidence_text, root=root)
                # Refuse a result if the inputs changed while assembling it.
                after = published.assess(connection, root, manifest, db, config, manifest_hash)
                if after.reasons or after.stale != state.stale or after.pending != state.pending:
                    fail("Index became stale during read; run build. " + "; ".join(after.reasons))
                if args.command != "evidence-render":
                    published.stamp_stale(state.stamp(result), state)
        if args.command == "evidence-render":
            sys.stdout.write(result)
            return 0
        sys.stdout.write(render_result(
            result, compact=args.command in ("get", "get-many") and args.format == "compact",
            max_output_chars=(args.max_output_chars
                              if args.command in ("get", "get-many", "outline", "find-conflicts",
                                                  "check-answer") else None),
        ))
        if args.command == "evidence-check" and args.strict and set(result["states"]) != {"current"}:
            return evidence.NOT_CURRENT_EXIT
        return 0
    except (IndexError_, RetrieverFailure, OSError, UnicodeError, ValueError, sqlite3.Error) as error:
        print(f"context-index: {error}", file=sys.stderr)
        return 1



if __name__ == "__main__":
    sys.exit(main())
