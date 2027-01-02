"""Document validity windows and successor links, evaluated at read time against an ``as_of`` date.

``tools/review_events/validity.py`` records, append-only, that a catalog receipt is effective from and/or
through a date and which receipts succeed it. Nothing is built into the index: a read loads the
validated store, evaluates each declared document against ``as_of`` (default: today, UTC) and marks it,
so recording a declaration or moving ``as_of`` needs no rebuild.

A window is inclusive at both ends. ``as_of`` before ``effective_from`` is ``not_yet_effective``; after
``effective_to`` is ``expired``; otherwise, and for a document with no declaration, ``current``. Expired
and not-yet-effective text is never hidden: the document carries the low-confidence reason
``expired-document`` or ``not-yet-effective`` with its window and successors, and ``search
--low-confidence last|exclude`` treats it as low like any other low-confidence document.
"""

from datetime import datetime, timezone
import json

from tools.context_index import confidence
from tools.context_index.context_index import fail, overlay_store, read_overlay

LABEL = "Document-validity"

CURRENT, EXPIRED, NOT_YET = "current", "expired", "not_yet_effective"
STATES = (CURRENT, EXPIRED, NOT_YET)
REASON = {EXPIRED: "expired-document", NOT_YET: "not-yet-effective"}
MAX_SUCCESSORS = 16
_UNSET = object()


def _store():
    return overlay_store("validity", LABEL)


def as_of_date(value=None):
    """The ``as_of`` date: ``value`` (YYYY-MM-DD) or today in UTC when it is omitted."""
    if value is None:
        return datetime.now(timezone.utc).date()
    store = _store()
    try:
        return store.parse_date(value, "as_of")
    except store.contract.ReviewError as error:
        fail(str(error))


def load(root):
    """The validated declaration snapshot, or None without a store; an invalid store refuses the read."""
    return read_overlay("validity", LABEL, root)


def state_of(record, as_of):
    """``current``, ``expired`` or ``not_yet_effective`` for ``record`` (a declaration or None) on ``as_of``."""
    if record is None:
        return CURRENT
    store = _store()
    first, last = record["effective_from"], record["effective_to"]
    if first is not None and as_of < store.parse_date(first, "effective_from"):
        return NOT_YET
    if last is not None and as_of > store.parse_date(last, "effective_to"):
        return EXPIRED
    return CURRENT


class Validity:
    """The declarations of one read, evaluated at ``as_of``, with the documents they apply to."""

    def __init__(self, connection, snapshot, as_of, explicit):
        self.snapshot, self.as_of, self.explicit = snapshot, as_of, explicit
        self.active = {} if snapshot is None else snapshot.active
        self.by_path, self.paths, self.receipt_of = {}, {}, {}
        needed = set(self.active) | {item for record in self.active.values() for item in record["superseded_by"]}
        if needed:
            for path, receipt in connection.execute(
                    "SELECT path, json_extract(payload,'$.source.receipt_id') FROM rendition_documents "
                    "WHERE json_extract(payload,'$.source.receipt_id') IN (SELECT value FROM json_each(?)) "
                    "ORDER BY path", (json.dumps(sorted(needed)),)):
                self.paths.setdefault(receipt, []).append(path)
                self.receipt_of[path] = receipt
                if receipt in self.active:
                    self.by_path[path] = receipt
        self._blocks, self._families = {}, None

    @property
    def present(self):
        return self.snapshot is not None

    def state(self, receipt):
        return state_of(self.active.get(receipt), self.as_of)

    def family(self, path):
        """A key shared by the documents of one declared edition family (receipts linked by ``superseded_by``)."""
        if self._families is None:
            parent = {}

            def find(item):
                while parent.setdefault(item, item) != item:
                    parent[item] = parent[parent[item]]
                    item = parent[item]
                return item
            for item, record in self.active.items():
                for successor in record["superseded_by"]:
                    parent[find(successor)] = find(item)
            self._families = {item: find(item) for item in list(parent)}
        return self._families.get(self.receipt_of.get(path))

    def effective_at(self, connection, path):
        """``(timestamp or date, basis)`` of ``path``'s effective time, or ``(None, "catalog-ingested-at")``.

        A declared ``effective_from`` (basis ``declared-validity``) wins over the date the index recorded from a
        Collector receipt (``collector-effective-at``); with neither, receipt order is all there is and the
        basis says so: a date is never guessed."""
        record = self.active.get(self.by_path.get(path))
        if record is not None and record["effective_from"] is not None:
            return record["effective_from"], "declared-validity"
        row = connection.execute("SELECT json_extract(payload,'$.effective.at') FROM rendition_documents "
                                 "WHERE path=?", (path,)).fetchone()
        if row is not None and row[0] is not None:
            return row[0], "collector-effective-at"
        return None, "catalog-ingested-at"

    def _successors(self, receipt):
        return [{"receipt_id": item, "locators": list(self.paths.get(item, ())),
                 "in_selection": item in self.paths, "state": self.state(item)}
                for item in self.active[receipt]["superseded_by"]] if receipt in self.active else []

    def _current_successors(self, receipt):
        """Receipts that carry on from ``receipt``: current successors, following expired ones further."""
        found, seen, pending = [], {receipt}, list(self.active[receipt]["superseded_by"])
        while pending:
            item = pending.pop(0)
            if item in seen:
                continue
            seen.add(item)
            state = self.state(item)
            if state == CURRENT:
                found.append(item)
            elif state == EXPIRED and item in self.active:
                pending.extend(self.active[item]["superseded_by"])
        return found

    def block(self, path):
        """The validity block of a document with a declaration, else None (undeclared means current)."""
        receipt = self.by_path.get(path)
        if receipt is None:
            return None
        if receipt not in self._blocks:
            record, state = self.active[receipt], self.state(receipt)
            block = {"state": state, "declared": True, "receipt_id": receipt,
                     "effective_from": record["effective_from"], "effective_to": record["effective_to"],
                     "validity_id": record["validity_id"], "declared_at": record["recorded_at"],
                     "superseded_by": self._successors(receipt)}
            if state == EXPIRED:
                current = self._current_successors(receipt)
                block["current_successors"] = [
                    {"receipt_id": item, "locators": list(self.paths.get(item, ())), "in_selection": item in self.paths}
                    for item in current[:MAX_SUCCESSORS]]
                if len(current) > MAX_SUCCESSORS:
                    block["current_successors_truncated"] = len(current) - MAX_SUCCESSORS
                newer = next((path for item in block["current_successors"] for path in item["locators"]), None)
                if newer is not None:
                    block["newer_version"] = newer  # a locator ``get`` resolves: the newer selected edition
            self._blocks[receipt] = block
        return self._blocks[receipt]

    def view(self, path):
        """What a read shows for ``path``: its block, or ``current`` with ``declared: false``."""
        return self.block(path) or {"state": CURRENT, "declared": False}

    def shown(self):
        """Whether reads carry validity: a store exists or the caller chose ``as_of``."""
        return self.present or self.explicit

    def reason_for(self, path):
        """``(reason code, details)`` when ``path`` is not current on ``as_of``, else None."""
        block = self.block(path)
        if block is None or block["state"] == CURRENT:
            return None
        window = f"effective {block['effective_from'] or '…'} to {block['effective_to'] or '…'}"
        detail = f"{block['receipt_id']} {window}; as_of {self.as_of.isoformat()}"
        if block["state"] == EXPIRED:
            carried = [item["receipt_id"] for item in block["current_successors"]]
            detail += "; current successors: " + (", ".join(carried) if carried else "none declared")
        return REASON[block["state"]], [detail]

    def apply(self, path, current):
        """``current`` (a confidence label) with the validity reason when ``path`` is not current."""
        found = self.reason_for(path)
        return current if found is None else confidence.with_reason(current, *found)

    def label_text(self, path, text):
        """The stored label text of ``path`` with the validity reason applied (unchanged when current)."""
        if self.reason_for(path) is None:
            return text
        return json.dumps(self.apply(path, json.loads(text)), ensure_ascii=False)

    def not_current_paths(self):
        """Documents the declarations make expired or not yet effective on ``as_of``."""
        return sorted(path for path in self.by_path if self.reason_for(path) is not None)

    def stamp(self, result):
        """Echo ``as_of`` on a result when reads carry validity."""
        if self.shown():
            result["as_of"] = self.as_of.isoformat()
        return result

    def summary(self, connection):
        """Status counts: documents by validity state on ``as_of`` (undeclared documents are current)."""
        if self.snapshot is None:
            return {"store": "absent"}
        total = connection.execute("SELECT count(*) FROM documents").fetchone()[0]
        counts = {EXPIRED: 0, NOT_YET: 0}
        for path in self.by_path:
            state = self.state(self.by_path[path])
            if state in counts:
                counts[state] += 1
        declared = len(self.by_path)
        return {"store": "present", "state_token": self.snapshot.state["state_token"],
                "as_of": self.as_of.isoformat(), "declared_receipts": len(self.active),
                "declared_receipts_outside_selection": sum(1 for item in self.active
                                                           if item not in self.paths),
                "documents": {CURRENT: total - counts[EXPIRED] - counts[NOT_YET], EXPIRED: counts[EXPIRED],
                              NOT_YET: counts[NOT_YET]},
                "declared_documents": declared}


def read(connection, root, as_of=None):
    """The ``Validity`` of one read: the store at ``root`` evaluated against ``as_of`` (``None``: today)."""
    return Validity(connection, load(root), as_of_date(as_of), as_of is not None)
