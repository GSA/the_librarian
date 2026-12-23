"""One end-user search and what the backend says it actually did (Kata batn).

``observe`` runs a case's search as an end user would (version fence, confidence floor, adapter and, when nothing is
found, the lexical absence check), times the whole, and classifies the request from the backend's own report with
``mode_status``. Nothing here reads a document body into a report."""
import time

from tools.context_index import context_index as index
from tools.substrate.errors import COVERAGE_INCOMPLETE, NOT_LEXICAL, SubstrateFailure

LEXICAL, HYBRID = "lexical", "hybrid"
# A backend declining to answer absence (coverage or lane) is a refusal, not a wrong answer and not an outage.
REFUSALS = (COVERAGE_INCOMPLETE, NOT_LEXICAL)


def complete(coverage):
    """True when docbank's coverage block says every scoped document was read for the request."""
    return (isinstance(coverage, dict) and coverage.get("state") == "complete"
            and coverage.get("complete_documents") == coverage.get("scoped_documents"))


def mode_status(backend, requested, details, failed):
    """How one search went, from what the backend reported it did. Only ``verified`` measures the mode asked for.

    ``failed`` (the request raised), ``no-request`` (an empty fence sent nothing to docbank), ``mixed`` (requests of
    one search ran in different modes), ``fallback`` (it ran in another mode than requested), ``degraded`` (docbank
    named a degradation) and, for hybrid, ``incomplete`` (coverage was not complete) are never a measurement."""
    if failed:
        return "failed"
    if backend == "local":
        return "verified"
    requests = (details or {}).get("requests") or []
    if not requests:
        return "no-request"
    actual = {request.get("actual_mode") for request in requests}
    if len(actual) > 1:
        return "mixed"
    if actual != {requested}:
        return "fallback"
    if any(request.get("degradations") for request in requests):
        return "degraded"
    if requested == HYBRID and not all(complete(request.get("coverage")) for request in requests):
        return "incomplete"
    return "verified"


def kind(case):
    return ("absence" if case.get("expect_absent") else
            "known" if case.get("expect_paths") or case.get("expect_locators") else "other")


def observe(retriever, backend, case, mode, *, floor=None, min_similarity=None, absence=True):
    """One search of ``case`` in ``mode``: ``found`` (the ``SearchResult``), ``absence`` (lexical, when nothing was
    found), ``failed`` and ``refusal`` codes, the backend's ``details``, its mode ``status`` and ``ms`` for the whole."""
    filters = {"path": case.get("path"), "confidence": floor or case.get("low_confidence", "include")}
    scope = dict(filters)
    if backend == "docbank":
        filters["mode"] = mode
        if mode == HYBRID and min_similarity is not None:
            filters["min_similarity"] = min_similarity
    seen = {"found": None, "absence": None, "failed": None, "refusal": None, "details": {}}
    begin = time.perf_counter()
    try:
        found = retriever.search(case["query"], limit=case["k"], filters=filters)
        seen.update(found=found, details=dict(found.details))
        if absence and mode == LEXICAL and not found.hits and found.filtered is None:
            try:  # absence is lexical only, whatever mode was asked for
                seen["absence"] = {key: value for key, value in retriever.absence(case["query"], filters=scope).items()
                                   if key != "lane"}
            except SubstrateFailure as error:
                seen["refusal" if error.code in REFUSALS else "failed"] = error.code
    except (SubstrateFailure, index.IndexError_) as error:
        seen["failed"] = getattr(error, "code", type(error).__name__)
    seen["ms"] = (time.perf_counter() - begin) * 1000
    seen["status"] = mode_status(backend, mode, seen["details"], seen["failed"] is not None)
    return seen
