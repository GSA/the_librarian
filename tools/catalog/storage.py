"""The catalog database file: location and permissions, the writer lock, guarded connections,
schema and lookup structures, and the full inspection that verifies everything stored in it."""

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
import uuid

from tools import durable, policy, validation_scope
from tools.file_identity import KeyedConnection, file_key
from tools.catalog.contracts import (
    CatalogError, GraphValidator, WriterBusy, canonical, exact, fingerprint, require, text, validate_record,
)

AUTHORITY = "catalog-metadata-only"
DB_NAME = "catalog.sqlite3"
VERSION = 1
APPLICATION_ID = 0x4C434154
SUPERSEDED_APPLICATION_ID = 0x46434154


SQL = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE revisions(
 revision INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, actor TEXT NOT NULL,
 reason TEXT NOT NULL, committed_at TEXT NOT NULL, input_hash TEXT NOT NULL,
 record_count INTEGER NOT NULL CHECK(record_count>0), previous_hash TEXT NOT NULL,
 revision_hash TEXT NOT NULL);
CREATE TABLE versions(
 revision INTEGER NOT NULL REFERENCES revisions(revision), ordinal INTEGER NOT NULL,
 record_id TEXT NOT NULL, payload TEXT NOT NULL, payload_hash TEXT NOT NULL,
 PRIMARY KEY(revision,ordinal), UNIQUE(revision,record_id));
CREATE TABLE current_records(
 record_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
 ordinal INTEGER NOT NULL,
 FOREIGN KEY(revision,ordinal) REFERENCES versions(revision,ordinal));
CREATE INDEX versions_record ON versions(record_id,revision);
"""

# Derived lookup structures (Kata 1h7h). They replace the substring scans that referrer and path-claim
# checks used, hold nothing that is not already in ``versions`` and are verified against it on every
# replay. A catalog either has none of them (``legacy``, scans) or all of them exactly as written here.
LOOKUP_FIELDS = ("path", "receipt_id", "parent_id", "artifact_id", "from_id", "to_id")
REFERENCE_FIELDS = ("receipt_id", "parent_id", "artifact_id", "from_id", "to_id")


def _lookup_expression(field):
    return f"json_extract(payload,'$.data.{field}')"


LOOKUP_OBJECTS = {
    **{f"versions_lookup_{field}": (
        "index", f"CREATE INDEX versions_lookup_{field} ON versions({_lookup_expression(field)}) "
                 f"WHERE {_lookup_expression(field)} IS NOT NULL") for field in LOOKUP_FIELDS},
    "refs": ("table", "CREATE TABLE refs(ref TEXT NOT NULL, revision INTEGER NOT NULL, ordinal INTEGER NOT NULL, "
                      "PRIMARY KEY(ref,revision,ordinal)) WITHOUT ROWID"),
    "versions_lookup_refs": ("trigger", "CREATE TRIGGER versions_lookup_refs AFTER INSERT ON versions "
                             "WHEN json_extract(NEW.payload,'$.kind')='receipt' BEGIN "
                             "INSERT OR IGNORE INTO refs SELECT j.value,NEW.revision,NEW.ordinal "
                             "FROM json_each(NEW.payload,'$.data.source_ids') j; END"),
}
REFS_FROM_VERSIONS = ("INSERT OR IGNORE INTO refs SELECT j.value,v.revision,v.ordinal FROM versions v, "
                      "json_each(v.payload,'$.data.source_ids') j WHERE json_extract(v.payload,'$.kind')='receipt'")


# Substrate identity map (Kata 0ga7). The Librarian keeps sole authority over receipt, source, artifact and
# rendition identity and the SHA-256 pins; this table binds each retained original or rendition to a backend
# handle (``local``, ``docbank``) that is only a storage attribute. It lives in the catalog database, so it
# shares the catalog's transactions, snapshots and backups, but it is not part of the immutable revision
# history: rebinding after a backend re-seed changes backend ids and nothing else. A catalog either has none
# of it (``absent``, as every catalog before this) or all of it exactly as written here;
# ``catalog_store.commit_identity_map`` creates it on first use.
_HEX64 = "length({c})=64 AND {c} NOT GLOB '*[^0-9a-f]*'"
BACKEND_KINDS = ("local", "docbank")
_FIXED_COLUMNS = ("receipt_id", "artifact_id", "source_id", "rendition_path", "collector_receipt_id", "origin_key",
                  "backend_kind")
# A hash column may change only to follow a catalog re-pin (``identity_map.repin``): the new blob hash must be
# the artifact's current pin and the source hash that of its original (the artifact itself, or its parent).
_PIN_OF = ("(SELECT json_extract(v.payload,'$.data.sha256') FROM current_records c JOIN versions v "
           "ON v.revision=c.revision AND v.ordinal=c.ordinal WHERE c.record_id={record})")
_PARENT = ("(SELECT json_extract(v.payload,'$.data.parent_id') FROM current_records c JOIN versions v "
           "ON v.revision=c.revision AND v.ordinal=c.ordinal WHERE c.record_id=NEW.artifact_id)")
_NOT_CURRENT = ("NEW.backend_blob_sha256 IS NOT " + _PIN_OF.format(record="NEW.artifact_id")
                + " OR NEW.source_sha256 IS NOT CASE WHEN NEW.rendition_path IS NULL THEN NEW.backend_blob_sha256 "
                + "ELSE " + _PIN_OF.format(record=_PARENT) + " END")
_PINNED_COLUMNS = ("source_sha256", "rendition_sha256", "backend_blob_sha256")
IDENTITY_OBJECTS = {
    "substrate_identity_map": ("table", f"""CREATE TABLE substrate_identity_map(
 receipt_id TEXT NOT NULL, artifact_id TEXT NOT NULL, source_id TEXT NOT NULL, rendition_path TEXT,
 source_sha256 TEXT NOT NULL CHECK({_HEX64.format(c="source_sha256")}),
 rendition_sha256 TEXT CHECK(rendition_sha256 IS NULL OR ({_HEX64.format(c="rendition_sha256")})),
 collector_receipt_id TEXT, origin_key TEXT NOT NULL,
 backend_kind TEXT NOT NULL CHECK(backend_kind IN ({",".join(repr(kind) for kind in BACKEND_KINDS)})),
 backend_document_id TEXT NOT NULL, backend_version_id TEXT NOT NULL,
 backend_blob_sha256 TEXT NOT NULL CHECK({_HEX64.format(c="backend_blob_sha256")}),
 bound_at_revision INTEGER NOT NULL REFERENCES revisions(revision), bound_at TEXT NOT NULL,
 CHECK((rendition_path IS NULL)=(rendition_sha256 IS NULL)),
 CHECK(backend_blob_sha256=COALESCE(rendition_sha256,source_sha256)))"""),
    "substrate_identity_backend_version": (
        "index", "CREATE UNIQUE INDEX substrate_identity_backend_version "
                 "ON substrate_identity_map(backend_kind,backend_version_id)"),
    "substrate_identity_receipt_artifact": (
        "index", "CREATE UNIQUE INDEX substrate_identity_receipt_artifact "
                 "ON substrate_identity_map(receipt_id,backend_kind,artifact_id)"),
    "substrate_identity_rendition": (
        "index", "CREATE UNIQUE INDEX substrate_identity_rendition "
                 "ON substrate_identity_map(rendition_path,backend_kind) WHERE rendition_path IS NOT NULL"),
    "substrate_identity_join": (
        "index", "CREATE INDEX substrate_identity_join ON substrate_identity_map(source_sha256,origin_key)"),
    "substrate_identity_collector": (
        "index", "CREATE INDEX substrate_identity_collector ON substrate_identity_map(collector_receipt_id) "
                 "WHERE collector_receipt_id IS NOT NULL"),
    "substrate_identity_fixed": (
        "trigger", "CREATE TRIGGER substrate_identity_fixed BEFORE UPDATE ON substrate_identity_map WHEN "
                   + " OR ".join(f"OLD.{column} IS NOT NEW.{column}" for column in _FIXED_COLUMNS)
                   + " OR ((" + " OR ".join(f"OLD.{column} IS NOT NEW.{column}" for column in _PINNED_COLUMNS)
                   + f") AND ({_NOT_CURRENT}))"
                   + " BEGIN SELECT RAISE(ABORT,'identity map keys are immutable'); END"),
    "substrate_identity_kept": (
        "trigger", "CREATE TRIGGER substrate_identity_kept BEFORE DELETE ON substrate_identity_map "
                   "BEGIN SELECT RAISE(ABORT,'identity map bindings are never deleted'); END"),
}
IDENTITY_REFUSAL = "Substrate identity map structures are incomplete or differ from the contract"


def safe_path(path, *, probe=False):
    """``path`` made absolute and checked for traversal and symlinks. Inside an ingest validation scope
    (``tools/validation_scope.py``) ancestors already checked are not walked again, but a path that does
    not exist yet (a write that creates it follows) is walked in full, unless ``probe`` marks an existence
    check of a path nothing will create (a SQLite sidecar or journal)."""
    path = Path(path)
    require(".." not in path.parts, "Filesystem traversal is forbidden")
    path = path.absolute()
    require(not validation_scope.has_symlink(path, probe=probe), "Symlink paths are forbidden")
    return path


def private_directory(path):
    path = safe_path(path)
    missing = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(path.is_dir() and stat.S_IMODE(path.stat().st_mode) == 0o700,
            "Catalog directories must have mode 0700")
    for created in reversed(missing):
        durable.fsync_directory_later(created.parent, fsync_directory)
    return path


def private_file(path):
    path = safe_path(path)
    require(path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o600,
            "Database/snapshot must exist as a private regular file (0600)")
    return path


def locations(root, *, allow_missing=False):
    root = safe_path(root)
    require(root.is_dir(), "Corpus root must exist")
    try:
        rel_home = policy.validate_instance_roots(
            root, allow_missing=("catalog", "review-event") if allow_missing else ()
        )["catalog_home"]
    except ValueError as error:
        raise CatalogError(str(error)) from error
    home = safe_path(root / rel_home)
    return home, home / DB_NAME, home / "backups"


def fsync_directory(path):
    durable.fsync_directory(safe_path(path))


def seal(path):
    durable.fsync_file(safe_path(path))
    fsync_directory(path.parent)


def reserve(path):
    durable.reserve(safe_path(path))


# Seconds a writer waits for another process's catalog lock before WriterBusy.
WRITER_WAIT_SECONDS = 10.0
# Seconds a SQLite reader waits for a writer's in-progress commit.
BUSY_TIMEOUT_SECONDS = 10.0
_held = threading.local()


@contextmanager
def writer_lock(home, wait=None):
    import fcntl
    private_directory(home)
    key = str(safe_path(home))
    held = getattr(_held, "homes", None)
    if held is None:
        held = _held.homes = set()
    # Re-entry from this thread can never succeed by waiting, so it fails at once.
    wait = 0 if key in held else WRITER_WAIT_SECONDS if wait is None else wait
    descriptor = os.open(safe_path(home / "writer.lock"),
                         os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600,
                "Writer lock must be a private regular file")
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise WriterBusy("Another catalog writer is active; retry later") from error
                time.sleep(0.05)
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
    finally:
        os.close(descriptor)


def _writer_active(home):
    """Whether another holder has the catalog writer lock (never this thread)."""
    import fcntl
    if str(safe_path(home)) in getattr(_held, "homes", ()):
        return False
    try:
        descriptor = os.open(safe_path(home / "writer.lock"), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)


def _await_journal(path):
    """Let a reader wait out a supported writer's rollback journal, boundedly.

    A journal left without a writer holding the lock is abandoned and still
    needs explicit recovery.
    """
    journal = Path(str(path) + "-journal")
    deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
    while journal.exists() and _writer_active(path.parent):
        if time.monotonic() >= deadline:
            raise WriterBusy("Another catalog writer is active; retry later")
        time.sleep(0.02)


def _journal_state(path):
    """Classify the rollback journal as none, live (a writer holds the lock) or abandoned.

    Holding the lock shared while looking keeps a writer from starting between
    the writer check and the journal check, and a finishing writer deletes its
    journal before releasing the lock, so neither is mistaken for abandoned.
    """
    import fcntl
    journal = safe_path(str(path) + "-journal", probe=True)
    home = path.parent
    if str(safe_path(home)) in getattr(_held, "homes", ()):
        return "abandoned" if journal.exists() else "none"
    try:
        descriptor = os.open(safe_path(home / "writer.lock"), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return "abandoned" if journal.exists() else "none"
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return "live" if journal.exists() else "none"
        return "abandoned" if journal.exists() else "none"
    finally:
        os.close(descriptor)


def connect(path, write=False):
    path = private_file(path)
    if not write:
        _await_journal(path)
    deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
    while True:
        for suffix in ("-wal", "-shm"):
            require(not safe_path(str(path) + suffix, probe=True).exists(), "SQLite sidecar present; explicit recovery required")
        state = _journal_state(path)
        if state == "none":
            break
        # A writer can journal between _await_journal and here: a live writer's
        # journal is waited out; only one with no writer is abandoned.
        require(state == "live" and not write, "SQLite sidecar present; explicit recovery required")
        if time.monotonic() >= deadline:
            raise WriterBusy("Another catalog writer is active; retry later")
        time.sleep(0.02)
    before = file_key(path)
    connection = sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                                 uri=True, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None,
                                 factory=KeyedConnection)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        require(connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete",
                "Unsupported SQLite journal mode")
        if write:
            connection.execute("PRAGMA synchronous=FULL")
        # The pragmas above opened the file; the path must still be the same file.
        require(file_key(path) == before, "Catalog file replaced while opening; retry")
        connection.opened = before
    except (CatalogError, OSError, sqlite3.Error):
        connection.close()
        raise
    return connection


def trigger_sql(table, action):
    return (f"CREATE TRIGGER immutable_{table}_{action} BEFORE {action.upper()} ON {table} "
            "BEGIN SELECT RAISE(ABORT,'immutable catalog history'); END")


def schema_sql():
    """Complete storage structure without records, identities or filesystem operations."""
    triggers = "\n".join(
        trigger_sql(table, action) + ";"
        for table in ("metadata", "revisions", "versions")
        for action in ("update", "delete")
    )
    lookup = "\n".join(sql + ";" for _, sql in LOOKUP_OBJECTS.values())
    identity = "\n".join(sql + ";" for _, sql in IDENTITY_OBJECTS.values())
    return (f"PRAGMA application_id={APPLICATION_ID};\nPRAGMA user_version={VERSION};\n{SQL}\n{triggers}\n"
            f"{lookup}\n{identity}\n")


LOOKUP_REFUSAL = ("Catalog lookup structures are incomplete or differ from the revision history; "
                  "run migrate-indexes --rebuild")


def lookup_shape(connection):
    """``legacy`` (no lookup structures), ``indexed`` (all, exactly as written) or ``partial`` (anything else)."""
    names = list(LOOKUP_OBJECTS)
    found = {row[0]: (row[1], row[2]) for row in connection.execute(
        f"SELECT name,type,sql FROM sqlite_master WHERE name IN ({','.join('?' * len(names))})", names)}
    if not found:
        return "legacy"
    return "indexed" if found == {name: LOOKUP_OBJECTS[name] for name in names} else "partial"


def drop_lookup(connection):
    """Remove every lookup structure (a catalog without them is the ``legacy`` shape)."""
    for name, (kind, _) in reversed(list(LOOKUP_OBJECTS.items())):
        connection.execute(f"DROP {kind.upper()} IF EXISTS {name}")


def create_lookup(connection):
    """Create the lookup structures and fill ``refs`` from ``versions``."""
    for name, (kind, sql) in LOOKUP_OBJECTS.items():
        if kind != "trigger":
            connection.execute(sql)
    connection.execute(REFS_FROM_VERSIONS)
    connection.execute(LOOKUP_OBJECTS["versions_lookup_refs"][1])


def identity_shape(connection):
    """``absent`` (a catalog from before the map), ``present`` (all of it, exactly as written) or ``partial``."""
    names = list(IDENTITY_OBJECTS)
    found = {row[0]: (row[1], row[2]) for row in connection.execute(
        f"SELECT name,type,sql FROM sqlite_master WHERE name IN ({','.join('?' * len(names))})", names)}
    if not found:
        return "absent"
    return "present" if found == {name: IDENTITY_OBJECTS[name] for name in names} else "partial"


def create_identity_map(connection):
    for _, sql in IDENTITY_OBJECTS.values():
        connection.execute(sql)


def pairs(items):
    result = {}
    for key, value in items:
        require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def decode(value):
    try:
        return json.loads(value, object_pairs_hook=pairs,
                          parse_constant=lambda value: (_ for _ in ()).throw(CatalogError("Nonfinite JSON")))
    except (ValueError, TypeError, RecursionError) as error:
        raise CatalogError("Invalid JSON") from error


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        require(parsed.tzinfo is not None and parsed.utcoffset() is not None, "Timestamp requires timezone")
    except (TypeError, ValueError) as error:
        raise CatalogError("Invalid timestamp") from error


def make_state(metadata, revision, head, count):
    state = {"authority": AUTHORITY, "store_id": metadata["store_id"], "revision": revision,
             "records": count, "head_hash": head}
    state["state_token"] = fingerprint(state)
    return state


# Payloads proven valid by validate_record. Validation is a pure function of the
# exact payload text, so re-inspecting immutable history need not repeat it. Keyed by the
# SHA-256 of the payload text (32 bytes each, not the text), so the memo stays small.
_VALID_PAYLOADS = set()
_VALID_PAYLOADS_LIMIT = 500_000


def _member_record(member):
    """Decode and check one stored payload; returns (record, payload text).

    The fast path decodes once, validates, encodes the canonical text once and compares both the
    text and its digest with what is stored. Any failure at all falls back to the original
    step-by-step checks, which raise the refusal for that input.
    """
    payload = member["payload"]
    try:
        record = json.loads(payload)
        digest = hashlib.sha256(payload.encode("utf-8")).digest()
        if digest not in _VALID_PAYLOADS:
            validate_record(record)
        if canonical(record) == payload and member["payload_hash"] == digest.hex():
            if len(_VALID_PAYLOADS) >= _VALID_PAYLOADS_LIMIT:
                _VALID_PAYLOADS.clear()
            _VALID_PAYLOADS.add(digest)
            return record, payload
    except (ValueError, TypeError, RecursionError, KeyError, AttributeError, UnicodeError):
        pass
    record = decode(payload)
    validate_record(record)
    require(payload == canonical(record) and member["payload_hash"] == fingerprint(record),
            "Payload integrity mismatch")
    return record, payload


def _check_store(connection):
    """Physical integrity, store metadata and immutable triggers; returns ``(metadata, lookup shape)``."""
    application_id = connection.execute("PRAGMA application_id").fetchone()[0]
    require(application_id != SUPERSEDED_APPLICATION_ID,
            "Superseded FCAT catalog identity; explicit migration or re-initialization is required")
    require(application_id == APPLICATION_ID, "Not a catalog store")
    require(connection.execute("PRAGMA user_version").fetchone()[0] == VERSION, "Unsupported catalog version")
    require([row[0] for row in connection.execute("PRAGMA integrity_check")] == ["ok"],
            "SQLite integrity check failed")
    require(not list(connection.execute("PRAGMA foreign_key_check")), "Foreign-key integrity check failed")
    metadata = dict(connection.execute("SELECT key,value FROM metadata"))
    exact(metadata, {"store_id", "created_at", "authority", "contract_version"}, "store metadata")
    require(metadata["authority"] == AUTHORITY and metadata["contract_version"] == str(VERSION),
            "Catalog contract mismatch")
    try:
        require(str(uuid.UUID(metadata["store_id"])) == metadata["store_id"], "Invalid store identity")
    except ValueError as error:
        raise CatalogError("Invalid store identity") from error
    timestamp(metadata["created_at"])
    for table in ("metadata", "revisions", "versions"):
        for action in ("update", "delete"):
            row = connection.execute("SELECT sql FROM sqlite_master WHERE name=? AND type='trigger'",
                                     (f"immutable_{table}_{action}",)).fetchone()
            require(row is not None and row[0] == trigger_sql(table, action), "Immutable trigger changed")
    shape = lookup_shape(connection)
    require(shape != "partial", LOOKUP_REFUSAL)
    require(identity_shape(connection) != "partial", IDENTITY_REFUSAL)
    require({row[0] for row in connection.execute("SELECT DISTINCT revision FROM versions")}
            == {row[0] for row in connection.execute("SELECT revision FROM revisions")},
            "Invalid revision membership")
    return metadata, shape


def _revisions(connection):
    """Stream ``(revision number, revision row, its version rows)`` in order, one revision at a time."""
    members_cursor = connection.execute("SELECT * FROM versions ORDER BY revision,ordinal")
    ahead = members_cursor.fetchone()
    for revision, batch in enumerate(connection.execute("SELECT * FROM revisions ORDER BY revision"), 1):
        members = []
        while ahead is not None and ahead["revision"] == revision:
            members.append(ahead)
            ahead = members_cursor.fetchone()
        yield revision, dict(batch), members


def _check_revision(batch, revision, previous, members):
    require(batch["revision"] == revision and batch["previous_hash"] == previous, "Broken revision chain")
    text(batch["actor"], "Actor", 200)
    text(batch["request_id"], "Request ID", 200)
    text(batch["reason"], "Revision reason")
    timestamp(batch["committed_at"])
    require(batch["record_count"] == len(members) and members, "Revision count mismatch")


def _revision_records(members):
    """The validated records of one revision's version rows and their (verified canonical) payload texts."""
    records, payloads = [], []
    for ordinal, member in enumerate(members):
        require(member["ordinal"] == ordinal, "Broken revision ordinal")
        record, payload = _member_record(member)
        require(member["record_id"] == record["id"], "Record identity mismatch")
        records.append(record)
        payloads.append(payload)
    # Each record was validated above and the revision is nonempty; only the duplicate-ID check remains.
    require(len({record["id"] for record in records}) == len(records), "Duplicate IDs in submission")
    return records, payloads


def _check_revision_hashes(batch, payloads):
    # The canonical text of {"actor","reason","records"} with the (verified canonical) payloads in place.
    require(batch["input_hash"] == hashlib.sha256((
        f'{{"actor":{canonical(batch["actor"])},"reason":{canonical(batch["reason"])},'
        f'"records":[{",".join(payloads)}]}}').encode("utf-8")).hexdigest(),
        "Revision input hash mismatch")
    require(batch["revision_hash"] == fingerprint({k: v for k, v in batch.items() if k != "revision_hash"}),
            "Revision chain hash mismatch")


def _check_projection(connection, projection, shape, expected_refs):
    """``current_records`` and (when present) ``refs`` must equal what the replayed history implies."""
    rows = 0
    for row in connection.execute("SELECT * FROM current_records"):
        rows += 1
        require(projection.get(row["record_id"]) == (row["revision"], row["ordinal"]),
                "Current records differ from immutable revision history")
    require(rows == len(projection), "Current records differ from immutable revision history")
    if shape == "indexed":
        require({tuple(row) for row in connection.execute("SELECT ref,revision,ordinal FROM refs")} == expected_refs,
                LOOKUP_REFUSAL)


def inspect(connection, detail=True):
    """Verify physical integrity, every historical payload/graph, chain, and current projection.

    Returns ``(state, current, histories, batches, committed_states)``. History is streamed, so
    with ``detail=False`` nothing is retained beyond the checks and only ``state`` is filled in
    (the other four are None); callers that need the records or revisions ask for the detail.
    """
    metadata, shape = _check_store(connection)
    expected_refs = set()  # what the payloads imply for the lookup table, when the catalog has one
    projection = {}
    current, histories, batches, committed_states = ({}, {}, [], {}) if detail else (None, None, None, None)
    graph = GraphValidator()  # same refusals as validate_graph(current), without re-walking history
    previous, revision = "", 0
    for revision, batch, members in _revisions(connection):
        _check_revision(batch, revision, previous, members)
        records, payloads = _revision_records(members)
        for ordinal, record in enumerate(records):
            projection[record["id"]] = (revision, ordinal)
            if shape == "indexed" and record["kind"] == "receipt":
                expected_refs.update((source_id, revision, ordinal) for source_id in record["data"]["source_ids"])
        graph.apply(records)
        _check_revision_hashes(batch, payloads)
        previous = batch["revision_hash"]
        if detail:
            for record in records:
                current[record["id"]] = record
                histories.setdefault(record["id"], []).append({
                    "revision": revision, "request_id": batch["request_id"], "actor": batch["actor"],
                    "reason": batch["reason"], "committed_at": batch["committed_at"], "record": record,
                })
            batches.append(batch)
            committed_states[revision] = make_state(metadata, revision, previous, len(projection))
    _check_projection(connection, projection, shape, expected_refs)
    state = make_state(metadata, revision, previous, len(projection))
    return state, current, histories, batches, committed_states


def file_hash(path):
    return durable.sha256_file(private_file(path))

def _head_state(connection):
    """State derived from the metadata, newest revision and current-record count alone."""
    metadata = dict(connection.execute("SELECT key,value FROM metadata"))
    latest = connection.execute(
        "SELECT revision,revision_hash FROM revisions ORDER BY revision DESC LIMIT 1").fetchone()
    count = connection.execute("SELECT count(*) FROM current_records").fetchone()[0]
    return make_state(metadata, latest["revision"] if latest else 0,
                      latest["revision_hash"] if latest else "", count)

