"""The semantic lane: cosine candidates over stored passage vectors, filtered before any limit (Kata bdq2).

The same boundaries the lexical lane applies in SQL are applied here before ranking: the published selection,
snapshot staleness, ``path`` scope, declared validity on ``as_of``, integrity flags, open corrections and
contradictions and the ``low_confidence`` mode. A passage below ``min_similarity`` is never a candidate. No index
or authority store is written, and this module only reads ``context_index`` through its public helpers.
"""
import heapq
import json
from math import sumprod

from tools.hybrid import store as vectors


def eligibility(connection, root, path, versions, low_confidence, as_of):
    """``(allowed paths or None, low paths, corrected sections, validity)`` for the filters of one search.

    ``allowed`` is None when every selected, non-stale document may be searched. ``corrected`` is
    ``[(path, line_start, line_end)]`` of sections carrying an open claim correction."""
    from tools.context_index import context_index as index, corrections, contradictions, flags, validity
    versions = index.validate_scope(connection, path, versions, low_confidence)
    restriction, extra = index.scope_clause(path, versions, connection)
    allowed = {row[0] for row in connection.execute(
        "SELECT s.path FROM documents s JOIN documents d ON d.path=s.path WHERE 1=1" + restriction, extra)}
    placed = corrections.sections(connection, corrections.place(connection, corrections.load(root)))
    disputed = corrections.sections(connection, contradictions.place(connection, contradictions.load(root)))
    open_ids = sorted(key for key, found in placed.items() if any(p["open"] for p in found))
    corrected = [tuple(row) for row in connection.execute(
        "SELECT path,line_start,line_end FROM sections WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(open_ids),))]
    flagged = flags.load(connection)
    checked = validity.read(connection, root, as_of)
    changed = {*flagged.documents, *checked.not_current_paths()}
    low = {row[0] for row in connection.execute("SELECT path FROM document_confidence WHERE level='low'")} | changed
    return allowed, low, corrected, (placed, disputed, flagged, checked)


class Context:
    """What one search needs to label a hit: the open corrections, contradictions, flags and validity."""

    def __init__(self, placed, disputed, flagged, checked):
        self.placed, self.disputed, self.flagged, self.checked = placed, disputed, flagged, checked


def scan(store, config, query_vector, allowed, low, corrected, low_confidence, *, path=None, depth=50):
    """Candidates ``[(similarity, path, locator, line_start, line_end, is_low)]`` best first, at most ``depth``.

    Everything below ``config.min_similarity`` is left out, as are disallowed documents and, for
    ``low_confidence=exclude``, low-confidence passages (counted in the second return value)."""
    fingerprint = bytes.fromhex(config.fingerprint)
    held = {}
    for item in corrected:
        held.setdefault(item[0], []).append(item[1:])
    sql = ("SELECT p.path,p.locator,p.line_start,p.line_end,v.vector FROM passages p JOIN vectors v "
           "ON v.content_sha256=p.content_sha256 AND v.fingerprint=?")
    parameters = [fingerprint]
    if path is not None:
        sql += " WHERE p.path=?"
        parameters.append(path)
    scale = 127.0 if config.dtype == "int8" else 1.0
    floor, found, excluded = config.min_similarity, [], 0
    for row in store.execute(sql, parameters):
        if row[0] not in allowed:
            continue
        similarity = sumprod(query_vector, vectors.unpack(row[4], config.dtype)) / scale
        if similarity < floor:
            continue
        is_low = row[0] in low or any(start <= row[3] and row[2] <= end for start, end in held.get(row[0], ()))
        if is_low and low_confidence == "exclude":
            excluded += 1
            continue
        found.append((similarity, row[0], row[1], row[2], row[3], is_low))
    key = lambda item: ((item[5] if low_confidence == "last" else False), -item[0], item[1], item[2])  # noqa: E731
    return heapq.nsmallest(depth, found, key=key), excluded
