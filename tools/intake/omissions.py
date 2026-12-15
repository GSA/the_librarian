"""Body-free record of why an inbox path is not indexed, and the read-only lookup over it (Kata e3ja).

Intake leaves a per-path trace for some omissions only (a receipt, a ledger ``docs`` row, a review
event) and none for others (a classification refusal has no receipt and no row). This module keeps one
``omissions`` row per ``(system, path)`` with a closed disposition and a short body-free reason code,
written in the ledger transaction of the run that observed it:

* ``ingest`` (every run, whole inbox): the classification refusals ``needs-reader``, ``needs-runtime``,
  ``unreadable``, ``empty``, ``over-limit``, ``skipped-asset``, ``skipped-artifact`` and ``unsafe-path``
  (reason: the refusal code), ``excluded`` (reason: the rule id) and admitted files that ended
  ``failed``, ``changed-since-intake`` or ``not-processed``. A path that is healthy again loses its row.
* ``qualify``: ``pending-review``, ``rejected``, ``deferred`` and ``exception`` (reason: the review code).
* ``deselect --apply``: ``deselected`` (reason ``rule:<id>``, ``duplicate-of:<receipt>`` or ``receipt``)
  for each removed selection the ledger maps to an inbox path.

``seen`` is 0 once a later ingest run no longer finds the path in the inbox, so a moved or deleted file is
reported as missing from the inbox instead of as never ingested. A row holds no file content, hash or
size. It is an observation of the inbox, not a function of the saved requests (a refused file has none),
so ``audit`` recomputes the classification rows from a fresh ``classify`` rather than from the ledger.

``lookup`` is read-only (SQLite ``mode=ro``) and answers one inbox path or one receipt with ``indexed``,
``not-indexed`` (disposition and reason) or ``unknown``: no record at all, which is not "not indexed".
Scope: the caller names the path or receipt, nothing is listed. Without ``expose`` an answer carries no
system label, receipt ID, ledger state, or inbox path the caller did not supply, and a ``duplicate-of``
target that is not itself selected is withheld; ``expose`` (the MCP ``--expose-catalog``) adds them.
"""
import re
import sqlite3
import time

from . import docs, store
from .contracts import IntakeError, require

REFUSALS = ("needs-reader", "needs-runtime", "unreadable", "empty", "over-limit", "skipped-asset",
            "skipped-artifact", "unsafe-path")
RUN_OUTCOMES = ("failed", "changed-since-intake", "not-processed")
QUALIFICATIONS = ("pending-review", "rejected", "deferred", "exception")
EXCLUDED, DESELECTED, GONE = "excluded", "deselected", "missing-from-inbox"
INGESTED = "ingested"  # path-to-receipt observation, kept only while the optional ``docs`` table is absent
# Rows an ingest run rewrites from the inbox alone, and the subset ``audit`` can recompute without a run.
CLASSIFIED = (*REFUSALS, EXCLUDED)
HISTORY = (*QUALIFICATIONS, DESELECTED)
CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}")
RECEIPT = re.compile(r"D0*[1-9][0-9]*")
DUPLICATE = "duplicate-of:"
PATH_LIMIT = 4096
COLUMNS = ("system", "path", "disposition", "reason", "receipt_id", "seen", "last_run")


def present(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='omissions'").fetchone() is not None


def code(value):
    """``value`` when it is a short body-free code, ``None`` for nothing, else a fixed placeholder."""
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and CODE.fullmatch(value) else "unrecognized-code"


def wanted(entry):
    """``(disposition, reason, receipt_id)`` an ingest report entry leaves behind, or None for none."""
    kind = entry["disposition"]
    if kind == EXCLUDED:
        return EXCLUDED, code(entry.get("rule") or "agent-origin"), entry.get("receipt_id")
    if kind in REFUSALS:
        return kind, code(entry.get("code")), None
    if kind == "admit" and entry.get("outcome") in RUN_OUTCOMES:
        why = "/".join(str(part) for part in (entry.get("stage"), entry.get("code")) if part)
        return entry["outcome"], code(why), entry.get("receipt_id")
    return None


def _upsert(c, system, path, disposition, reason, receipt_id, now, seen=1):
    c.execute("INSERT OR REPLACE INTO omissions(%s) VALUES (%s)" % (",".join(COLUMNS), ",".join("?" * len(COLUMNS))),
              (system, path, disposition, reason, receipt_id, seen, now))


def _drop(c, system, path):
    c.execute("DELETE FROM omissions WHERE system=? AND path=?", (system, path))


def _saved(c, system):
    return {row["path"]: dict(row) for row in c.execute("SELECT * FROM omissions WHERE system=?", (system,))}


def _same(row, found):
    return row is not None and (row["disposition"], row["reason"], row["receipt_id"]) == tuple(found) and row["seen"]


def record_run(c, system, entries, now=None, complete=True):
    """Bring this cohort's rows in line with one whole-inbox ingest report, in the caller's transaction.

    A row that already equals what would be written is left alone, so replaying an unchanged inbox writes
    nothing. A review or ``deselected`` row survives while the path's receipt is unchanged. A path the run
    did not find in the inbox keeps its row (or gains a ``missing-from-inbox`` one if the ledger had
    ingested it) with ``seen=0``; it is never dropped. ``complete`` is False when the walk covered only part
    of the inbox (an agent-origin include list), so an unwalked path proves nothing.
    """
    if not present(c):
        return
    now = time.time() if now is None else now
    saved, walked = _saved(c, system), set()
    no_docs = not docs.present(c)
    for entry in entries:
        path = entry["relative"]
        walked.add(path)
        row, found = saved.get(path), wanted(entry)
        if found is None and no_docs and entry.get("receipt_id") and entry.get("outcome") in ("extracted", "received"):
            # Without ``docs`` nothing else maps this healthy path to its receipt; keep that one fact.
            found = (INGESTED, None, entry["receipt_id"])
        if found is None:
            if row is None:
                continue
            if row["disposition"] in HISTORY and row["receipt_id"] == entry.get("receipt_id") and entry["disposition"] == "admit":
                if not row["seen"]:
                    _upsert(c, system, path, row["disposition"], row["reason"], row["receipt_id"], now)
            else:
                _drop(c, system, path)
        elif not _same(row, found):
            _upsert(c, system, path, *found, now)
    if not complete:
        return
    receipts = {r["path"]: r["receipt_id"] for r in c.execute("SELECT path, receipt_id FROM docs WHERE system=?", (system,))
                } if docs.present(c) else {}
    for path in (set(saved) | set(receipts)) - walked:
        row = saved.get(path)
        if row is None:
            _upsert(c, system, path, GONE, None, receipts[path], now, seen=0)
        elif row["seen"]:
            c.execute("UPDATE omissions SET seen=0, last_run=? WHERE system=? AND path=?", (now, system, path))


def record_qualification(c, system, entries, now=None):
    """Record the review outcome of each extracted entry that did not qualify; a qualified one drops its row."""
    if not present(c):
        return
    now = time.time() if now is None else now
    saved = _saved(c, system)
    # A path whose newest-or-older revision qualified in this run is served: a sibling revision that did not
    # qualify (same path, different receipt) must not overwrite its absence of a row.
    served = {e["relative"] for e in entries if e.get("qualification") == "qualified"}
    for entry in entries:
        outcome, path = entry.get("qualification"), entry["relative"]
        row = saved.get(path)
        if outcome == "qualified":
            if row is not None and row["disposition"] in HISTORY:
                _drop(c, system, path)
                saved.pop(path)
        elif outcome in QUALIFICATIONS:
            if path in served or entry.get("ancestor_selected"):
                continue  # another revision of this record is selected and serves the path
            if (row is not None and row["disposition"] == DESELECTED and row["receipt_id"] == entry.get("receipt_id")
                    and entry.get("review_code") == "review-superseded"):
                continue  # the operator's removal stays the reason
            found = (outcome, code(entry.get("review_code")), entry.get("receipt_id"))
            if not _same(row, found):
                _upsert(c, system, path, *found, now)
                saved[path] = dict(zip(COLUMNS, (system, path, *found, 1, now)))


def record_deselected(c, entries, now=None):
    """Record each removed selection the ledger maps to an inbox path (the ``deselect`` plan entries)."""
    if not present(c):
        return
    now = time.time() if now is None else now
    for entry in entries:
        if entry.get("system") and entry.get("inbox_path"):
            _upsert(c, entry["system"], entry["inbox_path"], DESELECTED, code(entry["reason"]), entry["receipt_id"], now)


def counts(c):
    """``{disposition: paths}``; ``None`` without the table."""
    if not present(c):
        return None
    return {d: n for d, n in c.execute("SELECT disposition, count(*) FROM omissions GROUP BY disposition ORDER BY 1")}


def audit(root, entries, system):
    """Differences between the classification rows and what ``entries`` (a fresh ``classify``) imply.

    Read-only. Compares only the rows an inbox walk alone determines (refusals and rule exclusions);
    run outcomes, reviews and removals come from run and review history the inbox cannot show.
    """
    expected = {}
    for entry in entries:
        found = wanted(entry)
        if found is not None and found[0] in CLASSIFIED:
            expected[entry["relative"]] = found[:2]
    with Reader(root) as c:
        if not present(c):
            return {"available": False, "differences": []}
        saved = {r["path"]: r for r in c.execute("SELECT * FROM omissions WHERE system=?", (system,))}
    found = []
    for path in sorted(set(expected) | {p for p, r in saved.items() if r["disposition"] in CLASSIFIED and r["seen"]}):
        row = saved.get(path)
        if path not in expected:
            found.append({"path": path, "kind": "extra"})
        elif row is None:
            found.append({"path": path, "kind": "missing"})
        elif (row["disposition"], row["reason"]) != expected[path]:
            found.append({"path": path, "kind": "differing"})
    return {"available": True, "differences": found,
            "counts": {"expected": len(expected), "rows": len(saved), "differences": len(found)}}


class Reader:
    """A read-only ledger connection (works on a read-only mount); writes nothing and takes no lock."""

    def __init__(self, root):
        self.root, self.home, self.db = store.locations(root)

    def __enter__(self):
        store.private(self.home, True)
        store.private(self.db)
        try:
            self.c = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=5)
            self.c.row_factory = sqlite3.Row
            require(self.c.execute("PRAGMA application_id").fetchone()[0] == store.APPLICATION_ID
                    and self.c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA, "incompatible_store")
        except sqlite3.Error as error:
            raise IntakeError("ledger_unavailable") from error
        return self.c

    def __exit__(self, *_):
        self.c.close()


def _rows(c, table, column, value, system):
    query = "SELECT * FROM %s WHERE %s=?" % (table, column) + ("" if system is None else " AND system=?")
    return {(r["system"], r["path"]): dict(r)
            for r in c.execute(query, (value,) if system is None else (value, system))}


def _answer(key, omitted, ingested, selected, queried, expose):
    """One ledger match's answer. ``selected`` is ``(rendition paths, receipt IDs)`` of the published selection."""
    paths, receipts = selected
    system, path = key
    receipt = (ingested or {}).get("receipt_id") or (omitted or {}).get("receipt_id")
    if receipt in receipts or (ingested is not None and ingested.get("rendition") in paths):
        found = {"status": "indexed"}
    elif omitted is not None and omitted["disposition"] not in (GONE, INGESTED):
        reason = omitted["reason"]
        if reason and reason.startswith(DUPLICATE) and not expose and reason[len(DUPLICATE):] not in receipts:
            reason = DUPLICATE.rstrip(":")  # the kept receipt is outside the selection: say only that it is a duplicate
        found = {"status": "not-indexed", "disposition": omitted["disposition"], "reason": reason}
    elif ingested is not None or (omitted is not None and omitted["disposition"] == INGESTED):
        # Ingested but not selected, with no recorded reason; the ledger state is shown only when exposed.
        found = {"status": "not-indexed", "disposition": "not-selected", "reason": "ingested-not-selected"}
    else:
        found = {"status": "not-indexed", "disposition": GONE, "reason": None}
    if omitted is not None:
        found["inbox_file"] = "present" if omitted["seen"] else "missing"
    if expose or found["status"] == "indexed":
        found["receipt_id"] = receipt
    if expose:
        found["system"] = system
        found["ledger_state"] = None if ingested is None else ingested["state"]
        if "path" not in queried:
            found["path"] = {"untrusted_text": path}
    return found


def lookup(root, *, renditions, path=None, receipt=None, system=None, expose=False):
    """Why an inbox ``path`` or a ``receipt`` is or is not indexed; see the module doc for the scope.

    ``renditions`` are the published selection's entries (each with ``path`` and ``receipt_id``). Exactly
    one of ``path`` and ``receipt`` is given; ``system`` narrows the answer to one cohort.
    """
    require((path is None) != (receipt is None), "omission_query_invalid")
    require(path is None or (isinstance(path, str) and 0 < len(path) <= PATH_LIMIT and "\0" not in path),
            "omission_query_invalid")
    require(receipt is None or (isinstance(receipt, str) and RECEIPT.fullmatch(receipt)), "omission_query_invalid")
    require(system is None or (isinstance(system, str) and 0 < len(system) <= 200), "omission_query_invalid")
    selected = ({r["path"] for r in renditions}, {r["receipt_id"] for r in renditions})
    queried = {"path": path} if path is not None else {"receipt": receipt}
    result = {"command": "omission", "query": queried, "scope": "whole-ledger" if expose else "published-selection"}
    column, value = ("path", path) if path is not None else ("receipt_id", receipt)
    with Reader(root) as c:
        if not present(c):
            return {**result, "status": "unavailable", "matches": [],
                    "notice": "This ledger has no omissions table; an intake run (or any ledger writer) adds it."}
        omitted = _rows(c, "omissions", column, value, system)
        ingested = _rows(c, "docs", column, value, system) if docs.present(c) else {}
    matches = [_answer(key, omitted.get(key), ingested.get(key), selected, queried, expose)
               for key in sorted(set(omitted) | set(ingested))]
    if not matches and receipt in selected[1]:
        matches = [{"status": "indexed", "receipt_id": receipt}]
    matches = matches or [{"status": "unknown"}]
    order = ("indexed", "not-indexed", "unknown")
    return {**result, "status": min((m["status"] for m in matches), key=order.index), "matches": matches,
            "notice": "unknown means no intake run recorded this path or receipt: it does not mean the file "
                      "is absent, and it is not the same as not-indexed. inbox_file missing means a later "
                      "ingest run no longer found the path in the inbox (moved or deleted)."}
