"""The Librarian-owned substrate identity map (Kata 0ga7; design from spike p4n0).

The catalog (``tools.catalog``) is the only authority for receipt, source, artifact and rendition identity,
for the SHA-256 pins and for supersession. This module binds those identities to a document-store backend's
handles (``local``, ``docbank``) in the catalog's ``substrate_identity_map`` table. A backend handle is a
storage attribute: it never becomes a Librarian key, and no locator, selection or index row holds one, so
wiping and re-seeding a backend changes handles only (``rebind``).

Join key from Collector to backend to Librarian: ``(source_sha256, origin_key)``, with ``rendition_sha256``
telling renditions of one source apart. ``origin_key`` is ``collector:<upstream_key>`` for a drop that carries
the Collector's upstream key and ``receipt:<receipt id>`` for any other upload, so equal bytes from different
upstream items stay distinct. Every binding is checked against the catalog's pin: a handle whose blob hash is
not the pinned hash is refused (``IntegrityMismatch``), a read re-checks it, and ``audit`` reports it in the
integrity audit's format so ``integrity.audit --record`` flags the documents (``integrity-changed``).
Nothing here reads or returns document text except ``read_verified``, which returns the backend's bytes.
"""
from datetime import datetime
import hashlib
import json

from tools.catalog import catalog_store, pins, storage
from tools.catalog.contracts import CatalogError, now
from tools.context_index import integrity
from tools.context_index.integrity import IntegrityMismatch
from tools.substrate.errors import (
    AMBIGUOUS_BINDING, BINDING_REFUSED, DocumentStoreFailure, INTEGRITY_MISMATCH, UNKNOWN_BINDING, UNKNOWN_VERSION)

ORIGINAL, RENDITION = "original", "generated-rendition"
IDENTITY = ("receipt_id", "artifact_id", "source_id", "rendition_path", "source_sha256", "rendition_sha256",
            "collector_receipt_id", "origin_key", "backend_kind")
CANDIDATE = ("backend_document_id", "backend_version_id", "backend_blob_sha256", "source_sha256", "origin_key")


def origin_key(receipt_id, upstream_key=None):
    """The origin half of the join key (see the module note)."""
    return f"collector:{upstream_key}" if upstream_key else f"receipt:{receipt_id}"


def _record(connection, record_id):
    row = connection.execute(
        "SELECT v.payload FROM current_records c JOIN versions v ON v.revision=c.revision AND v.ordinal=c.ordinal "
        "WHERE c.record_id=?", (record_id,)).fetchone()
    return None if row is None else json.loads(row[0])


def _pin(connection, artifact_id):
    """What the catalog pins for ``artifact_id``: ids, paths and hashes, or a refusal when it is not a present,
    hashed original or generated rendition of a registered receipt."""
    artifact = _record(connection, artifact_id)
    if artifact is None or artifact["kind"] != "artifact":
        raise DocumentStoreFailure(UNKNOWN_VERSION, "No catalog artifact: " + artifact_id)
    data = artifact["data"]
    if data["role"] not in (ORIGINAL, RENDITION) or data["presence"] != "present" or data["sha256"] is None:
        raise DocumentStoreFailure(BINDING_REFUSED, "Not a present, hashed original or rendition: " + artifact_id)
    receipt = _record(connection, data["receipt_id"]) if data["receipt_id"] else None
    if receipt is None or receipt["kind"] != "receipt" or not receipt["data"]["source_ids"]:
        raise DocumentStoreFailure(BINDING_REFUSED, "No registered receipt for: " + artifact_id)
    pin = {"receipt_id": receipt["id"], "artifact_id": artifact_id, "source_id": receipt["data"]["source_ids"][0],
           "path": data["path"], "role": data["role"], "blob_sha256": data["sha256"],
           "source_sha256": data["sha256"], "rendition_path": None, "rendition_sha256": None}
    if data["role"] == ORIGINAL:
        if receipt["data"]["artifact_id"] != artifact_id:
            raise DocumentStoreFailure(BINDING_REFUSED, "Not the receipt's original: " + artifact_id)
        return pin
    parent = _record(connection, data["parent_id"]) if data["parent_id"] else None
    if parent is None or parent["kind"] != "artifact" or parent["data"]["role"] != ORIGINAL \
            or parent["data"]["sha256"] is None or parent["data"]["presence"] != "present" \
            or parent["data"]["receipt_id"] != receipt["id"]:
        raise DocumentStoreFailure(BINDING_REFUSED, "Rendition has no original of its receipt: " + artifact_id)
    return {**pin, "source_sha256": parent["data"]["sha256"], "rendition_path": data["path"],
            "rendition_sha256": data["sha256"]}


def _mismatch(pin, found, problem="backend-hash-differs"):
    return IntegrityMismatch({"path": pin["path"], "kind": integrity._kind(pin["role"]), "problem": problem,
                              "expected": pin["blob_sha256"], "found": found})


def _same(row, wanted):
    return all(row[column] == wanted[column] for column in IDENTITY) and row["backend_document_id"] \
        == wanted["backend_document_id"] and row["backend_version_id"] == wanted["backend_version_id"]


def pin_of(root, artifact_id):
    """What the catalog pins for ``artifact_id`` (a present, hashed original or rendition): its receipt, path and
    ``blob_sha256``, the hash a backend blob must have before it can be bound. Refuses what ``bind`` refuses."""
    with pins.snapshot(root, write=False) as snapshot:
        return _pin(snapshot.connection, artifact_id)


def _check_collector(upstream_key, collector_receipt_id):
    from tools.intake import upload
    for name, value in (("upstream_key", upstream_key), ("collector_receipt_id", collector_receipt_id)):
        pattern = upload.COLLECTOR_ROOT[name]
        if value is not None and not (isinstance(value, str) and pattern.fullmatch(value)):
            raise DocumentStoreFailure(BINDING_REFUSED, "Malformed " + name)


def _bind_in(connection, state, store, artifact_id, version, upstream_key, collector_receipt_id):
    """One binding inside the caller's identity-map transaction (see ``bind``)."""
    pin = _pin(connection, artifact_id)
    if version.sha256 != pin["blob_sha256"]:
        raise _mismatch(pin, version.sha256)
    wanted = {**{key: pin[key] for key in ("receipt_id", "artifact_id", "source_id", "rendition_path",
                                          "source_sha256", "rendition_sha256")},
              "collector_receipt_id": collector_receipt_id, "backend_kind": store.name,
              "origin_key": origin_key(pin["receipt_id"], upstream_key),
              "backend_document_id": version.document_id, "backend_version_id": version.version_id,
              "backend_blob_sha256": version.sha256, "bound_at_revision": state["revision"],
              "bound_at": now()}
    found = connection.execute(
        "SELECT * FROM substrate_identity_map WHERE receipt_id=? AND backend_kind=? AND artifact_id=?",
        (wanted["receipt_id"], store.name, artifact_id)).fetchone()
    if found is not None:
        if not _same(dict(found), wanted):
            raise DocumentStoreFailure(BINDING_REFUSED, "Artifact is bound to another handle: " + artifact_id)
        return dict(found)
    connection.execute(
        f"INSERT INTO substrate_identity_map({','.join(wanted)}) VALUES ({','.join('?' * len(wanted))})",
        tuple(wanted.values()))
    return wanted


def bind(root, store, artifact_id, version, *, upstream_key=None, collector_receipt_id=None):
    """Bind ``artifact_id`` (an original or a generated rendition) to the handle ``version`` of ``store``.

    ``version.sha256`` is the hash the backend reports for its blob; it must equal the catalog's pin or
    ``IntegrityMismatch`` is raised and nothing is written. Binding the same handle again returns the same
    row; binding a different handle to a bound artifact is refused (use ``rebind``). With a supersession
    already in the catalog the backend is told (``propagate_supersession``). Returns the row."""
    return bind_many(root, store, [(artifact_id, version, upstream_key, collector_receipt_id)])[0]


def bind_many(root, store, items):
    """``bind`` for ``[(artifact_id, version, upstream_key, collector_receipt_id)]`` in one writer transaction
    (one verified snapshot, one seal, one attestation): a backfill of many originals pays the catalog's commit
    checks once. All or nothing: a refusal for any item writes none. Returns the rows in order."""
    for _, _, upstream_key, collector_receipt_id in items:
        _check_collector(upstream_key, collector_receipt_id)

    def apply(connection, state):
        return [_bind_in(connection, state, store, artifact, version, upstream, collector)
                for artifact, version, upstream, collector in items]
    try:
        rows = catalog_store.commit_identity_map(root, apply)
    except CatalogError as error:
        raise DocumentStoreFailure(BINDING_REFUSED, str(error)) from error
    propagate_supersession(root, store, [item[0] for item in items])
    return rows


def rebind(root, store, candidates, *, propagate=True):
    """Point existing bindings at a re-seeded backend's new handles; no Librarian identity changes.

    Each candidate is ``{backend_document_id, backend_version_id, backend_blob_sha256, source_sha256,
    origin_key[, rendition_sha256][, artifact_id]}``, what the backend now holds. An ``artifact_id`` narrows the
    match to that artifact: two receipts of one unchanged upstream item share every other key. It matches the one binding with that
    ``(source_sha256, origin_key, rendition_sha256)`` and its blob hash must equal the catalog's pin
    (``IntegrityMismatch`` otherwise). A candidate matching no binding or two is refused (all-or-nothing:
    nothing is written). Returns ``{rebound, unchanged, unmatched, unbound}``: the number of handles
    changed and left alone, the candidates with no binding and the artifacts no candidate named. A supersession
    whose handles the backend does not hold yet (a partial re-seed) is listed in ``deferred_supersession``."""
    kind = store.name

    def apply(connection, state):
        touched, rebound, unchanged, unmatched = set(), 0, 0, []
        for candidate in candidates:
            if not all(isinstance(candidate.get(key), str) for key in CANDIDATE):
                raise DocumentStoreFailure(BINDING_REFUSED, "Candidate lacks " + ", ".join(CANDIDATE))
            rows = connection.execute(
                "SELECT rowid,* FROM substrate_identity_map WHERE backend_kind=? AND source_sha256=? "
                "AND origin_key=? AND rendition_sha256 IS ? AND (? IS NULL OR artifact_id=?)",
                (kind, candidate["source_sha256"], candidate["origin_key"], candidate.get("rendition_sha256"),
                 candidate.get("artifact_id"), candidate.get("artifact_id"))
            ).fetchall()
            if not rows:
                unmatched.append({key: candidate[key] for key in ("source_sha256", "origin_key")}
                                 | {"rendition_sha256": candidate.get("rendition_sha256")})
                continue
            if len(rows) > 1 or rows[0]["rowid"] in touched:
                raise DocumentStoreFailure(AMBIGUOUS_BINDING, "More than one binding or candidate for one identity")
            row = rows[0]
            touched.add(row["rowid"])
            pin = _pin(connection, row["artifact_id"])
            if candidate["backend_blob_sha256"] != pin["blob_sha256"]:
                raise _mismatch(pin, candidate["backend_blob_sha256"])
            if (row["backend_document_id"], row["backend_version_id"]) == (
                    candidate["backend_document_id"], candidate["backend_version_id"]):
                unchanged += 1
                continue
            connection.execute(
                "UPDATE substrate_identity_map SET backend_document_id=?,backend_version_id=?,"
                "bound_at_revision=?,bound_at=? WHERE rowid=?",
                (candidate["backend_document_id"], candidate["backend_version_id"], state["revision"], now(),
                 row["rowid"]))
            rebound += 1
        unbound = [row[0] for row in connection.execute(
            "SELECT artifact_id FROM substrate_identity_map WHERE backend_kind=? "
            "AND rowid NOT IN (SELECT value FROM json_each(?)) ORDER BY artifact_id",
            (kind, json.dumps(sorted(touched))))]
        return {"rebound": rebound, "unchanged": unchanged, "unmatched": unmatched, "unbound": unbound}
    try:
        report = catalog_store.commit_identity_map(root, apply)
    except CatalogError as error:
        raise DocumentStoreFailure(BINDING_REFUSED, str(error)) from error
    report["deferred_supersession"] = []
    if propagate:
        report["deferred_supersession"] = propagate_supersession(root, store, deferred=True)[1]
    return report


def repin(root, store, candidates):
    """Recover bindings whose catalog pin changed (a re-pin) by pointing them at the replacement blob.

    Each candidate is ``{artifact_id, backend_document_id, backend_version_id, backend_blob_sha256}``: the
    handle that now holds the artifact's current pinned bytes. Only a binding that is stale (its stored hashes
    differ from the catalog's current pin of that artifact) can be re-pinned, and the replacement's blob hash
    must equal the current pin (``IntegrityMismatch`` otherwise). The row's hashes and handles follow the
    pin; receipt, source, artifact and rendition identity and the catalog history are untouched. All or
    nothing. The immutability trigger is lifted only inside this transaction, only after every candidate is
    checked against the pin, and restored from the contract before it commits, so no schema change is needed.
    Returns the repinned rows."""
    keys = ("artifact_id", "backend_document_id", "backend_version_id", "backend_blob_sha256")

    def apply(connection, state):
        updates, seen = [], set()
        for candidate in candidates:
            if not all(isinstance(candidate.get(key), str) for key in keys):
                raise DocumentStoreFailure(BINDING_REFUSED, "Candidate lacks " + ", ".join(keys))
            row = connection.execute(
                "SELECT rowid,* FROM substrate_identity_map WHERE backend_kind=? AND artifact_id=?",
                (store.name, candidate["artifact_id"])).fetchone()
            if row is None:
                raise DocumentStoreFailure(UNKNOWN_BINDING, "No identity map binding for: " + candidate["artifact_id"])
            if row["rowid"] in seen:
                raise DocumentStoreFailure(AMBIGUOUS_BINDING, "More than one candidate for: " + row["artifact_id"])
            seen.add(row["rowid"])
            pin = _pin(connection, row["artifact_id"])
            if candidate["backend_blob_sha256"] != pin["blob_sha256"]:
                raise _mismatch(pin, candidate["backend_blob_sha256"])
            if (row["source_sha256"], row["rendition_path"], row["rendition_sha256"], row["backend_blob_sha256"]) == (
                    pin["source_sha256"], pin["rendition_path"], pin["rendition_sha256"], pin["blob_sha256"]):
                raise DocumentStoreFailure(BINDING_REFUSED, "Binding is not stale (use rebind): " + row["artifact_id"])
            updates.append((row["rowid"], pin, candidate))
        trigger = "substrate_identity_fixed"
        connection.execute("DROP TRIGGER " + trigger)
        done = []
        for rowid, pin, candidate in updates:
            connection.execute(
                "UPDATE substrate_identity_map SET source_sha256=?,rendition_path=?,rendition_sha256=?,"
                "backend_blob_sha256=?,backend_document_id=?,backend_version_id=?,bound_at_revision=?,bound_at=? "
                "WHERE rowid=?",
                (pin["source_sha256"], pin["rendition_path"], pin["rendition_sha256"], pin["blob_sha256"],
                 candidate["backend_document_id"], candidate["backend_version_id"], state["revision"], now(), rowid))
            done.append(dict(connection.execute("SELECT * FROM substrate_identity_map WHERE rowid=?",
                                                (rowid,)).fetchone()))
        connection.execute(storage.IDENTITY_OBJECTS[trigger][1])
        return done
    try:
        rows = catalog_store.commit_identity_map(root, apply)
    except CatalogError as error:
        raise DocumentStoreFailure(BINDING_REFUSED, str(error)) from error
    propagate_supersession(root, store, [row["artifact_id"] for row in rows])
    return rows


def bindings(root, *, backend_kind=None, version_id=None, receipt_ids=None):
    """The identity map rows matching the filters; ``receipt_ids`` limits them to a selection scope."""
    with pins.snapshot(root, write=False) as snapshot:
        return snapshot.identity_rows(backend_kind=backend_kind, version_id=version_id, receipt_ids=receipt_ids)


def propagate_supersession(root, store, artifact_ids=None, *, deferred=False):
    """Tell ``store`` about each catalog supersession between bound originals: for every ``version-of``
    relationship from a bound original to a bound original it replaces (limited to those naming one of
    ``artifact_ids`` when given), ``store.mark_superseded(old handle, new handle)``. The catalog stays the
    source of truth and the call is idempotent. Returns ``[(old handle, new handle)]``. With ``deferred``
    (a rebind that may be partial) a pair whose old or new handle the store does not hold yet is skipped, not
    an error, and returns ``(applied, skipped)``."""
    with pins.snapshot(root, write=False) as snapshot:
        rows = [row for row in snapshot.identity_rows(backend_kind=store.name) if row["rendition_path"] is None]
        handle = {row["artifact_id"]: row["backend_version_id"] for row in rows}
        parents = snapshot.version_parents(sorted(handle))
    wanted = None if artifact_ids is None else set(artifact_ids)
    pairs = [(handle[parent], handle[child]) for child, olds in sorted(parents.items()) for parent in olds
             if parent in handle and (wanted is None or {child, parent} & wanted)]
    applied, skipped = [], []
    for old, new in pairs:
        if deferred and any(not _held(store, handle) for handle in (old, new)):
            skipped.append((old, new))
            continue
        store.mark_superseded(old, new)
        applied.append((old, new))
    return (applied, skipped) if deferred else applied


def _held(store, handle):
    try:
        store.get_version(handle)
    except DocumentStoreFailure as error:
        if error.code in (UNKNOWN_VERSION, UNKNOWN_BINDING):
            return False
        raise
    return True


def _current(snapshot, rows):
    """``[(row, pin)]``: what the catalog pins now for each binding. ``pin["usable"]`` is false unless the
    artifact is still a present, hashed original or rendition (and a rendition's original is too), so a
    binding on a deleted, unresolved or unhashed artifact fails closed. ``pin["path"]`` is never null."""
    data = {}
    for artifact_id, text in snapshot.texts([row["artifact_id"] for row in rows]).items():
        record = json.loads(text)
        if record["kind"] == "artifact":
            data[artifact_id] = record["data"]
    parents = {key: json.loads(text)["data"] for key, text in snapshot.texts(
        [d["parent_id"] for d in data.values() if d.get("parent_id")]).items() if json.loads(text)["kind"] == "artifact"}
    found = []
    for row in rows:
        d = data.get(row["artifact_id"])
        role = d["role"] if d else RENDITION if row["rendition_path"] else ORIGINAL
        usable = d is not None and d["role"] in (ORIGINAL, RENDITION) and d["presence"] == "present" \
            and d["sha256"] is not None
        source = d["sha256"] if d else None
        if usable and d["role"] == RENDITION:
            parent = parents.get(d["parent_id"])
            usable = parent is not None and parent["presence"] == "present" and parent["sha256"] is not None
            source = parent["sha256"] if usable else None
        found.append((row, {"path": (d and d["path"]) or row["rendition_path"] or row["artifact_id"], "role": role,
                            "blob_sha256": d["sha256"] if usable else row["backend_blob_sha256"],
                            "source_sha256": source, "usable": usable}))
    return found


def held_originals(root, store, *, bound_before):
    """The originals ``store`` holds for the catalog: ``[{path, sha256, bytes, artifact_id, backend_version_id}]``
    for every original bound before ``bound_before`` (an ISO timestamp from ``catalog.contracts.now``) whose
    catalog pin is still usable and whose backend version is live with exactly the pinned hash. Metadata only:
    no blob is read. An original that fails any check is left out, so a caller that stops keeping its own copy
    of the held ones never drops the only good copy. A backend outage is raised."""
    cutoff = datetime.fromisoformat(bound_before)
    with pins.snapshot(root, write=False) as snapshot:
        rows = [row for row in snapshot.identity_rows(backend_kind=store.name)
                if row["rendition_path"] is None and datetime.fromisoformat(row["bound_at"]) < cutoff]
        current = _current(snapshot, rows)
    found = []
    for row, pin in current:
        if not pin["usable"] or pin["blob_sha256"] != row["backend_blob_sha256"]:
            continue
        try:
            version = store.get_version(row["backend_version_id"])
        except DocumentStoreFailure as error:
            if error.code in (UNKNOWN_VERSION, UNKNOWN_BINDING):
                continue
            raise
        if version.sha256 == pin["blob_sha256"]:
            found.append({"path": pin["path"], "sha256": pin["blob_sha256"], "bytes": version.size,
                          "artifact_id": row["artifact_id"], "backend_version_id": row["backend_version_id"]})
    return sorted(found, key=lambda entry: entry["path"])


def _binding(snapshot, store, version_id):
    rows = snapshot.identity_rows(backend_kind=store.name, version_id=version_id)
    if not rows:
        raise DocumentStoreFailure(UNKNOWN_BINDING, "No identity map binding for handle: " + version_id)
    [(row, pin)] = _current(snapshot, rows)
    if not pin["usable"]:
        raise _mismatch(pin, None, "missing")
    return row, pin


def _check(row, pin, found):
    """Raise ``IntegrityMismatch`` unless ``found`` is the hash the catalog pins and the binding recorded."""
    if found != pin["blob_sha256"]:
        raise _mismatch(pin, found, "hash-differs")
    if found != row["backend_blob_sha256"] or row["source_sha256"] != pin["source_sha256"]:
        raise _mismatch(pin, found, "binding-stale")


def get(root, store, version_id):
    """The backend's ``Version`` for a bound handle; fails closed when its hash is not the catalog pin."""
    with pins.snapshot(root, write=False) as snapshot:
        row, pin = _binding(snapshot, store, version_id)
    version = store.get_version(version_id)
    _check(row, pin, version.sha256)
    return version


def read_verified(root, store, version_id):
    """The bytes of a bound handle, after hashing them against the catalog pin; ``IntegrityMismatch`` otherwise."""
    with pins.snapshot(root, write=False) as snapshot:
        row, pin = _binding(snapshot, store, version_id)
    try:
        raw = store.read(version_id)
    except DocumentStoreFailure as error:
        if error.code == INTEGRITY_MISMATCH:
            raise _mismatch(pin, None, "hash-differs") from error
        if error.code == UNKNOWN_VERSION:
            raise _mismatch(pin, None, "missing") from error
        raise
    _check(row, pin, hashlib.sha256(raw).hexdigest())
    return raw


def audit(root, store, *, limit=1000):
    """Mismatches (the integrity audit's entries) among the bindings of ``store``: each blob is read and hashed
    against the catalog pin. Read-only; ``integrity.audit(root, stores=[store])`` merges it into its report.
    A backend failure other than an unknown or altered blob (an outage, a timeout) is raised, not reported
    as a change."""
    with pins.snapshot(root, write=False) as snapshot:
        rows = snapshot.identity_rows(backend_kind=store.name)
        current = _current(snapshot, rows)
    found = []
    for row, pin in current:
        actual = problem = None
        if not pin["usable"]:
            problem = "missing"
        else:
            try:
                actual = hashlib.sha256(store.read(row["backend_version_id"])).hexdigest()
            except DocumentStoreFailure as error:
                if error.code == INTEGRITY_MISMATCH:
                    problem = "hash-differs"
                elif error.code == UNKNOWN_VERSION:
                    problem = "missing"
                else:
                    raise
            if problem is None and actual != pin["blob_sha256"]:
                problem = "hash-differs"
            elif problem is None and (actual != row["backend_blob_sha256"]
                                      or row["source_sha256"] != pin["source_sha256"]):
                problem = "binding-stale"
        if problem is not None:
            found.append({
                "path": pin["path"], "problem": problem, "kind": integrity._kind(pin["role"]),
                "expected": pin["blob_sha256"], "found": actual,
                "record": row["artifact_id"], "receipt": row["receipt_id"], "backend": row["backend_kind"]})
    return found[:limit], len(found), len(rows)
