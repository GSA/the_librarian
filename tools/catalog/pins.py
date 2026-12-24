"""Pin-only catalog reads: the stored text of current records, looked up by key, no file bytes (Kata xv0n).

A reader that proves an index fresh needs only what the catalog pinned at ingest (hashes, paths and
sizes, in the records themselves), not a copy of the whole current-record table. ``snapshot`` yields one
validated read transaction; ``texts`` and ``sidecars`` fetch a few records by key through the primary
key and the lookup indexes. Record payloads come back as the exact canonical text the validated store
holds, so two readers of the same revision derive the same digest from them.

Holding the read transaction blocks a writer's commit until it ends, so callers fetch in bounded
chunks and leave the ``with`` block as soon as they have what they need.
"""

from contextlib import closing, contextmanager
import json
import stat

from tools.catalog import catalog_store as store
from tools.catalog.contracts import require
from tools.catalog.storage import connect, identity_shape, locations, lookup_shape, _lookup_expression

CHUNK = 2000
_CURRENT = ("current_records c JOIN versions v ON v.revision=c.revision AND v.ordinal=c.ordinal")
_ROLE = "json_extract(v.payload,'$.data.role')='preserved-metadata'"
_ARTIFACT = "json_extract(v.payload,'$.kind')='artifact'"
_VERSION_OF = ("json_extract(v.payload,'$.kind')='relationship' "
               "AND json_extract(v.payload,'$.data.relation')='version-of'")


class Snapshot:
    """Keyed lookups in one validated read transaction of the catalog."""

    def __init__(self, connection, state):
        self.connection, self.state = connection, state
        self.indexed = lookup_shape(connection) == "indexed"
        self._all_sidecars = None
        self._all_versions = None
        self._all_children = None

    def texts(self, record_ids):
        """``{record id: payload text}`` of the current records with these ids; absent ids are omitted."""
        record_ids = list(record_ids)
        found = {}
        for start in range(0, len(record_ids), CHUNK):
            for row in self.connection.execute(
                    f"SELECT c.record_id, v.payload FROM {_CURRENT} "
                    "WHERE c.record_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(record_ids[start:start + CHUNK]),)):
                found[row[0]] = row[1]
        return found

    def sidecars(self, parent_ids):
        """``{parent id: [payload text]}`` of current ``preserved-metadata`` artifacts under these parents."""
        parent_ids = list(parent_ids)
        found = {}
        if not self.indexed:
            # No lookup structures: one scan serves every parent, instead of one scan per chunk.
            if self._all_sidecars is None:
                self._all_sidecars = {}
                for row in self.connection.execute(
                        f"SELECT json_extract(v.payload,'$.data.parent_id'), v.payload FROM {_CURRENT} "
                        f"WHERE {_ARTIFACT} AND {_ROLE}"):
                    self._all_sidecars.setdefault(row[0], []).append(row[1])
            return {parent: self._all_sidecars[parent] for parent in parent_ids if parent in self._all_sidecars}
        for start in range(0, len(parent_ids), CHUNK):
            for row in self.connection.execute(
                    f"SELECT json_extract(v.payload,'$.data.parent_id'), v.payload FROM versions v WHERE "
                    f"{_lookup_expression('parent_id')} IN (SELECT value FROM json_each(?)) "
                    f"AND {_ARTIFACT} AND {_ROLE}" + store._CurrentRecords.CURRENT,
                    (json.dumps(parent_ids[start:start + CHUNK]),)):
                found.setdefault(row[0], []).append(row[1])
        return found

    def receipt_scope(self, receipt_ids, *, limit=100):
        """``(registrations, records)`` of these receipts by keyed lookups, equal to what
        ``catalog_store.receipt_snapshot`` returns for them without copying every current record (Kata e284).

        Needs the lookup structures (``indexed``); the scope of a receipt is the receipt, its sources, its
        artifacts and the relationships touching those, ordered by id and bounded by ``limit``."""
        receipt_ids = list(dict.fromkeys(receipt_ids))
        receipts = {rid: store.decode(text) for rid, text in self.texts(receipt_ids).items()}
        require(all(r["kind"] == "receipt" for r in receipts.values()) and set(receipts) == set(receipt_ids),
                "Receipt missing from authoritative catalog")
        registrations, records = {}, {}
        for rid, receipt in receipts.items():
            members = {rid: receipt}
            for rec_id, text in self.texts(receipt["data"]["source_ids"]).items():
                members[rec_id] = store.decode(text)
            for row in self.connection.execute(
                    f"SELECT v.payload FROM versions v WHERE {_lookup_expression('receipt_id')}=? "
                    f"AND {_ARTIFACT}" + store._CurrentRecords.CURRENT, (rid,)):
                record = store.decode(row[0])
                members[record["id"]] = record
            ends = [record_id for record_id, record in members.items() if record["kind"] in ("artifact", "source")]
            for field in ("from_id", "to_id"):
                for start in range(0, len(ends), CHUNK):
                    for row in self.connection.execute(
                            f"SELECT v.payload FROM versions v WHERE {_lookup_expression(field)} IN "
                            "(SELECT value FROM json_each(?)) AND json_extract(v.payload,'$.kind')='relationship'"
                            + store._CurrentRecords.CURRENT, (json.dumps(ends[start:start + CHUNK]),)):
                        record = store.decode(row[0])
                        members[record["id"]] = record
            order = sorted(members)
            page = order[:limit]
            records[rid] = {"records": [members[i] for i in page], "count": len(page),
                            "total_matching": len(order), "next_after": page[-1] if len(order) > limit else None}
            artifact = self.texts([receipt["data"]["artifact_id"]])
            registrations[rid] = {"receipt": receipt, "artifact": store.decode(artifact[receipt["data"]["artifact_id"]]),
                                  "sources": [members[i] for i in receipt["data"]["source_ids"]]}
        return {"state": self.state, "registrations": registrations}, records

    def artifacts_at(self, path):
        """The decoded current artifact records that claim ``path``."""
        if self.indexed:
            rows = self.connection.execute(
                f"SELECT v.payload FROM versions v WHERE {_lookup_expression('path')}=? AND {_ARTIFACT}"
                + store._CurrentRecords.CURRENT, (path,))
        else:
            rows = self.connection.execute(
                f"SELECT v.payload FROM {_CURRENT} WHERE {_ARTIFACT} "
                "AND json_extract(v.payload,'$.data.path')=?", (path,))
        return [store.decode(row[0]) for row in rows]

    def identity_rows(self, *, backend_kind=None, version_id=None, receipt_ids=None, artifact_ids=None):
        """The substrate identity map rows (dicts) matching every filter given, oldest binding first.

        ``receipt_ids`` is the selection scope: only the rows of those receipts. A catalog without the map
        has no rows."""
        if identity_shape(self.connection) != "present":
            return []
        where, parameters = [], {}
        for column, value in (("backend_kind", backend_kind), ("backend_version_id", version_id)):
            if value is not None:
                where.append(f"{column}=:{column}")
                parameters[column] = value
        for column, values in (("receipt_id", receipt_ids), ("artifact_id", artifact_ids)):
            if values is not None:
                where.append(f"{column} IN (SELECT value FROM json_each(:{column}))")
                parameters[column] = json.dumps(sorted(set(values)))
        rows = self.connection.execute(
            "SELECT * FROM substrate_identity_map" + (" WHERE " + " AND ".join(where) if where else "")
            + " ORDER BY bound_at_revision, artifact_id, backend_kind", parameters)
        return [dict(row) for row in rows]

    def retained_files(self):
        """``(id, path, sha256, bytes, role, receipt id)`` of every present artifact with a path and a hash."""
        return list(self.connection.execute(
            "SELECT c.record_id, json_extract(v.payload,'$.data.path'), json_extract(v.payload,'$.data.sha256'),"
            "json_extract(v.payload,'$.data.bytes'), json_extract(v.payload,'$.data.role'),"
            f"json_extract(v.payload,'$.data.receipt_id') FROM {_CURRENT} WHERE {_ARTIFACT} "
            "AND json_extract(v.payload,'$.data.presence')='present' "
            "AND json_extract(v.payload,'$.data.path') IS NOT NULL "
            "AND json_extract(v.payload,'$.data.sha256') IS NOT NULL ORDER BY c.record_id"))

    def committed_at(self, record_ids):
        """``{record id: committed_at}`` of the revision that wrote each current record."""
        record_ids = list(record_ids)
        found = {}
        for start in range(0, len(record_ids), CHUNK):
            for row in self.connection.execute(
                    "SELECT c.record_id, r.committed_at FROM current_records c "
                    "JOIN revisions r ON r.revision=c.revision "
                    "WHERE c.record_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(record_ids[start:start + CHUNK]),)):
                found[row[0]] = row[1]
        return found

    def version_parents(self, artifact_ids):
        """``{from_id: [to_id]}`` of current ``version-of`` relationships from these artifacts."""
        artifact_ids = list(artifact_ids)
        found = {}
        if not self.indexed:
            if self._all_versions is None:
                self._all_versions = {}
                for row in self.connection.execute(
                        "SELECT json_extract(v.payload,'$.data.from_id'), "
                        f"json_extract(v.payload,'$.data.to_id') FROM {_CURRENT} "
                        f"WHERE {_VERSION_OF} ORDER BY c.record_id"):
                    self._all_versions.setdefault(row[0], []).append(row[1])
            return {aid: list(self._all_versions[aid]) for aid in artifact_ids if aid in self._all_versions}
        for start in range(0, len(artifact_ids), CHUNK):
            for row in self.connection.execute(
                    "SELECT json_extract(v.payload,'$.data.from_id'), "
                    "json_extract(v.payload,'$.data.to_id') FROM versions v WHERE "
                    f"{_lookup_expression('from_id')} IN (SELECT value FROM json_each(?)) "
                    f"AND {_VERSION_OF}" + store._CurrentRecords.CURRENT + " ORDER BY v.record_id",
                    (json.dumps(artifact_ids[start:start + CHUNK]),)):
                found.setdefault(row[0], []).append(row[1])
        return found

    def version_children(self, artifact_ids):
        """``{to_id: [from_id]}`` of current ``version-of`` relationships into these artifacts (the inverse of
        ``version_parents``: the versions that correct each one)."""
        artifact_ids = list(artifact_ids)
        found = {}
        if not self.indexed:
            if self._all_children is None:
                self._all_children = {}
                for row in self.connection.execute(
                        "SELECT json_extract(v.payload,'$.data.to_id'), "
                        f"json_extract(v.payload,'$.data.from_id') FROM {_CURRENT} "
                        f"WHERE {_VERSION_OF} ORDER BY c.record_id"):
                    self._all_children.setdefault(row[0], []).append(row[1])
            return {aid: list(self._all_children[aid]) for aid in artifact_ids if aid in self._all_children}
        for start in range(0, len(artifact_ids), CHUNK):
            for row in self.connection.execute(
                    "SELECT json_extract(v.payload,'$.data.to_id'), "
                    "json_extract(v.payload,'$.data.from_id') FROM versions v WHERE "
                    f"{_lookup_expression('to_id')} IN (SELECT value FROM json_each(?)) "
                    f"AND {_VERSION_OF}" + store._CurrentRecords.CURRENT + " ORDER BY v.record_id",
                    (json.dumps(artifact_ids[start:start + CHUNK]),)):
                found.setdefault(row[0], []).append(row[1])
        return found


@contextmanager
def snapshot(root, *, write=True):
    """One validated read transaction of the catalog at ``root`` as a ``Snapshot``.

    With ``write`` false nothing is written to the instance, not even the catalog's read-validation
    receipt (``catalog_store.observed_state``): a receipt that covers the file is still trusted, and
    otherwise the history is validated in full for this call only. The audit and verified reads use it.
    """
    home, db, _ = locations(root)
    require(home.is_dir() and stat.S_IMODE(home.stat().st_mode) == 0o700, "Catalog home missing or not private")
    with closing(connect(db)) as connection:
        connection.execute("BEGIN")
        state = (store.validated_state(connection, home) if write
                 else store.observed_state(connection, home, {}))
        yield Snapshot(connection, state)
