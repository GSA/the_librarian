"""Cited-passage scoring for the parity evaluation (Kata batn).

A document match does not prove a citation. A passage case names the document(s) that may hold a claim and the
claim; it is scored by reading the pinned section a hit or a citation names and checking that its own text holds the
claim. File ``librarian-passage-cases/1``: ``{"schema", "cases": [{"id", "paths": [...], "claim", "query"?, "k"?,
"locator"?, "locators"?, "expected_content_sha256"?, "expect"?}]}``. ``query`` scores search (the first of the top 10 hits whose
section holds the claim), ``locator`` scores the citation (resolve, then read the section it resolves to; ``locators`` names a backend's own
anchor, ``local`` or ``docbank``, where the two index differently), and
``expect`` (``correct`` by default, or ``stale``, ``missing``, ``wrong-section``) says what a citation check ought to
find, so a deliberately stale or missing citation must be reported as such and never be bound to some other text.
The file holds claim text: keep it private (an ignored ``config`` file); a report never does.

Search outcomes: ``correct`` (rank known), ``wrong-section`` (hits in the right document, none of whose sections hold
the claim), ``unreadable`` (such hits could not be read at their pinned version), ``miss``, ``error``. Citation
outcomes: ``correct``, ``wrong-section``, ``wrong-document``, ``stale``, ``missing``, ``superseded``, ``error``.
A case whose ``expect`` is not ``correct`` is a negative control for the citation check only. ``document_hit_at_k``
is what a document-level score would have said of the same searches. Passages found under different anchors count
when each section holds the claim. Zero evaluated passages is
``unproven``, never a pass."""
from collections import Counter
import re

from tools.substrate import parity_support as support, retrieval_observe as observed
from tools.substrate.errors import REFUSED, SubstrateFailure

SCHEMA = "librarian-passage-cases/1"
CUTOFF = 10
MAX_READ = 200000
EXPECTED = ("correct", "stale", "missing", "wrong-section")
FIELDS = {"id", "paths", "claim"}
OPTIONAL = {"query", "k", "locator", "locators", "expected_content_sha256", "expect"}
SHA256 = re.compile(r"[0-9a-f]{64}")


def validate(document):
    """The cases of a passage file, or ``ValueError`` naming the first problem (never the claim)."""
    if not isinstance(document, dict) or set(document) != {"schema", "cases"} or document["schema"] != SCHEMA:
        raise ValueError(f"Passage cases file must hold exactly: schema ({SCHEMA}), cases")
    seen = set()
    for case in document["cases"]:
        if not isinstance(case, dict) or FIELDS - case.keys() or case.keys() - FIELDS - OPTIONAL:
            raise ValueError("Each passage case needs id, paths and claim, and only known optional fields")
        name = case["id"]
        if not isinstance(name, str) or not name or name in seen:
            raise ValueError("Each passage case needs a unique id")
        seen.add(name)
        if not (isinstance(case["paths"], list) and case["paths"] and all(isinstance(p, str) for p in case["paths"])):
            raise ValueError(f"Passage case {name}: paths must list document paths")
        if not isinstance(case["claim"], str) or not support.normal(case["claim"]):
            raise ValueError(f"Passage case {name}: a claim with nothing left after normalization proves nothing")
        locators = case.get("locators", {})
        if not isinstance(locators, dict) or set(locators) - {"local", "docbank"}:
            raise ValueError(f"Passage case {name}: locators is a map of local and docbank locators")
        named = [*([case["locator"]] if "locator" in case else []), *locators.values()]
        if "query" not in case and not named:
            raise ValueError(f"Passage case {name}: needs a query, a locator or both")
        if "query" in case and (not isinstance(case["query"], str) or not case["query"].strip()):
            raise ValueError(f"Passage case {name}: query must be text")
        if "k" in case and (type(case["k"]) is not int or not 1 <= case["k"] <= 50):
            raise ValueError(f"Passage case {name}: k must be an integer 1..50")
        if not all(isinstance(item, str) and item.partition("#")[0] in case["paths"] for item in named):
            raise ValueError(f"Passage case {name}: a locator must name one of the paths")
        if "expect" in case and (case["expect"] not in EXPECTED or not named):
            raise ValueError(f"Passage case {name}: expect is one of {', '.join(EXPECTED)} and needs a locator")
        if "expected_content_sha256" in case and (not isinstance(case["expected_content_sha256"], str)
                                                  or not SHA256.fullmatch(case["expected_content_sha256"])):
            raise ValueError(f"Passage case {name}: expected_content_sha256 must be a SHA-256 hex digest")
    return document["cases"]


def _read(retriever, locator, source_hash=None):
    try:
        packet = retriever.get(locator, max_chars=MAX_READ, format="full", expected_source_hash=source_hash)
    except SubstrateFailure as error:
        return "", ("refused" if error.code == REFUSED else "error")
    if packet.get("status") in ("stale", "superseded"):
        return "", packet["status"]
    return " ".join(piece["text"] for piece in packet.get("pieces", ()) if "selected-section" in piece["reasons"]), "ok"


def read_section(retriever, locator, source_hash=None):
    """``(text, status)`` of the section's own text: the pinned section minus its descendants, which belong to
    their own headings (a claim in a child never makes the parent the cited passage). ``status`` is ``ok`` or why
    nothing was read: ``stale`` or ``superseded`` (a typed packet), ``refused`` or ``error``. Inherited context
    pieces are never read as the section."""
    text, status = _read(retriever, locator, source_hash)
    if status != "ok":
        return text, status
    path, _, anchor = locator.partition("#")
    try:  # a document root's own text is its preamble: every heading below it is a descendant
        children = [section["locator"] for section in retriever.outline(locator)["sections"]
                    if section["locator"].startswith(locator + "/" if anchor else path + "#")]
    except (SubstrateFailure, KeyError):
        return "", "error"
    for child in sorted(children, key=len):  # outermost first: a child's text already holds its own descendants
        inner, status = _read(retriever, child, source_hash)
        if status != "ok":
            return "", status
        text = text.replace(inner, "", 1) if inner else text
    return text, "ok"


def search_case(retriever, backend, mode, case, options):
    """The outcome of one passage search: ``(label, rank)``."""
    scored = {"query": case["query"], "k": case.get("k", CUTOFF), "path": None}
    seen = observed.observe(retriever, backend, scored, mode, min_similarity=options.get("min_similarity"),
                            absence=False)
    if seen["failed"] is not None or seen["status"] != "verified" and mode == observed.HYBRID:
        return ("error" if seen["failed"] is not None else "unverified"), None
    documents, unreadable, cache = 0, 0, {}
    for rank, hit in enumerate(seen["found"].hits[:CUTOFF], 1):
        if hit.record["path"] not in case["paths"]:
            continue
        documents += 1
        key = hit.locator
        if key not in cache:
            cache[key] = read_section(retriever, hit.locator, hit.version_id)
        text, status = cache[key]
        if status != "ok":
            unreadable += 1
        elif support.holds(text, case["claim"]):
            return "correct", rank
    return ("unreadable" if unreadable else "wrong-section" if documents else "miss"), None


def locator_of(case, backend):
    return case.get("locators", {}).get(backend, case.get("locator"))


def cite_case(retriever, case, locator):
    """The outcome of one citation check of ``locator``."""
    try:
        found = retriever.resolve(locator, expected_content_sha256=case.get("expected_content_sha256"),
                                  claim=case["claim"])
    except SubstrateFailure as error:
        return "missing" if error.code == REFUSED else "error"
    if found["status"] != "resolved":
        return found["status"]
    if found["resolved_locator"].partition("#")[0] not in case["paths"]:
        return "wrong-document"
    text, status = read_section(retriever, found["resolved_locator"])
    return ("correct" if support.holds(text, case["claim"]) else "wrong-section") if status == "ok" else (
        "stale" if status == "stale" else "missing" if status == "refused" else "error")


def score_search(retriever, backend, mode, cases, options):
    cases = [case for case in cases if "query" in case and case.get("expect", "correct") == "correct"]
    found, ranks = Counter(), []
    for case in cases:
        label, rank = search_case(retriever, backend, mode, case, options)
        found[label] += 1
        ranks.append(rank)
    total = len(cases)
    return {"evaluated": total, "observed": dict(sorted(found.items())),
            "hit_at_k": support.rate(found["correct"], total),
            "mrr": support.rate(sum(1 / rank for rank in ranks if rank), total),
            "document_hit_at_k": support.rate(found["correct"] + found["wrong-section"] + found["unreadable"], total)}


def score_citations(retriever, backend, cases):
    cases = [case for case in cases if locator_of(case, backend)]
    found, matched, silent = Counter(), 0, 0
    for case in cases:
        label, expected = cite_case(retriever, case, locator_of(case, backend)), case.get("expect", "correct")
        found[label] += 1
        matched += label == expected
        silent += expected in ("stale", "missing") and label in ("correct", "wrong-section", "wrong-document")
    return {"evaluated": len(cases), "observed": dict(sorted(found.items())), "matched": matched,
            "mismatched": len(cases) - matched, "silently_bound": silent}


def verdict(section, baseline=None, tolerance=None):
    """``unproven`` with nothing evaluated, else ``pass`` or ``fail``; a search tier is also compared with ``baseline``."""
    if not section["evaluated"]:
        return "unproven"
    if section["observed"].get("error") or section["observed"].get("unverified"):
        return "fail"
    if "mismatched" in section:
        return "pass" if section["mismatched"] == 0 else "fail"
    if baseline is not None and section is not baseline:
        for name in ("hit_at_k", "mrr"):
            if section[name] < baseline[name] - tolerance[name]:
                return "fail"
    return "pass"


def evaluate(ctx, cases, tiers, tolerance, options):
    """``{"evaluated", "status", "search": {tier: ...}, "citation": {backend: ...}}`` for the passage cases."""
    search = {name: {**score_search(getattr(ctx, backend), backend, mode, cases, options), "backend": backend,
                     "requested_mode": mode} for name, (backend, mode) in tiers.items()}
    citation = {backend: score_citations(getattr(ctx, backend), backend, cases) for backend in ("local", "docbank")}
    baseline = search["local-lexical"]
    for section in search.values():
        section["status"] = verdict(section, baseline, tolerance)
    for section in citation.values():
        section["status"] = verdict(section)
    statuses = [section["status"] for section in (*search.values(), *citation.values()) if section["evaluated"]]
    return {"evaluated": len(cases), "search": search, "citation": citation,
            "status": "unproven" if not statuses else "pass" if set(statuses) == {"pass"} else "fail"}
