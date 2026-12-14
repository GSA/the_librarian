"""Private transactional intake intent and recovery ledger."""
from contextlib import closing, contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import stat
import time

from tools import policy, validation_scope
from tools.durable import fsync_directory, reserve
from . import docs
from .contracts import IntakeError, LedgerBusy, decode, decode_request, digest, request_layout, require

APPLICATION_ID = 0x4C494E54
SCHEMA = 1
DDL = """
CREATE TABLE requests (
 correlation_id TEXT PRIMARY KEY, correction_of TEXT REFERENCES requests(correlation_id),
 raw BLOB NOT NULL, request_sha256 TEXT NOT NULL, root TEXT NOT NULL);
-- Kata 5m1h: every "who corrects this request" lookup (partial: most requests correct nothing).
CREATE INDEX IF NOT EXISTS requests_correction ON requests(correction_of) WHERE correction_of IS NOT NULL;
CREATE TABLE stages (
 correlation_id TEXT NOT NULL REFERENCES requests(correlation_id), stage_id TEXT NOT NULL,
 ordinal INTEGER NOT NULL, status TEXT NOT NULL, cycle INTEGER NOT NULL DEFAULT 0,
 intent TEXT, intent_sha256 TEXT, evidence TEXT, evidence_sha256 TEXT,
 PRIMARY KEY(correlation_id, stage_id), UNIQUE(correlation_id, ordinal));
CREATE TABLE attempts (
 correlation_id TEXT NOT NULL, stage_id TEXT NOT NULL, cycle INTEGER NOT NULL,
 ordinal INTEGER NOT NULL, started REAL NOT NULL, ended REAL,
 outcome TEXT, category TEXT, code TEXT, eligible_at REAL,
 PRIMARY KEY(correlation_id, stage_id, cycle, ordinal),
 FOREIGN KEY(correlation_id,stage_id) REFERENCES stages(correlation_id,stage_id));
CREATE TABLE replays (
 correlation_id TEXT NOT NULL, stage_id TEXT NOT NULL, cycle INTEGER NOT NULL,
 authorized_at REAL NOT NULL, PRIMARY KEY(correlation_id,stage_id,cycle),
 FOREIGN KEY(correlation_id,stage_id) REFERENCES stages(correlation_id,stage_id));
CREATE TABLE acknowledgments (
 correlation_id TEXT NOT NULL, stage_id TEXT NOT NULL, payload TEXT NOT NULL,
 payload_sha256 TEXT NOT NULL, PRIMARY KEY(correlation_id,stage_id),
 FOREIGN KEY(correlation_id,stage_id) REFERENCES stages(correlation_id,stage_id));
-- Kata 527a: the claim on an unfinished attempt while a process does its native work outside the writer
-- lock (one row per stage, present only while the attempt is unfinished). Additive: a ledger without
-- the table gets it from the next writer, and a stage with no row is unclaimed.
CREATE TABLE IF NOT EXISTS claims (
 correlation_id TEXT NOT NULL, stage_id TEXT NOT NULL, cycle INTEGER NOT NULL, ordinal INTEGER NOT NULL,
 owner TEXT NOT NULL, lease_until REAL NOT NULL, PRIMARY KEY(correlation_id, stage_id),
 FOREIGN KEY(correlation_id,stage_id) REFERENCES stages(correlation_id,stage_id));
-- Kata e3ja: body-free reason a path is not indexed (an observation of the inbox, not derived from the
-- requests above: refused files never get one). Additive: a ledger without it gets it from the next writer.
CREATE TABLE IF NOT EXISTS omissions (
 system TEXT NOT NULL, path TEXT NOT NULL, disposition TEXT NOT NULL, reason TEXT, receipt_id TEXT,
 seen INTEGER NOT NULL DEFAULT 1, last_run REAL NOT NULL,
 PRIMARY KEY(system, path)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS omissions_receipt ON omissions(receipt_id) WHERE receipt_id IS NOT NULL;
-- Derived (Kata e22r): one row per cohort document, recomputable from the requests above.
CREATE TABLE docs (
 system TEXT NOT NULL, path TEXT NOT NULL, format TEXT NOT NULL,
 submission_id TEXT NOT NULL, suffix TEXT NOT NULL DEFAULT '', sha256 TEXT NOT NULL,
 receipt_id TEXT NOT NULL, original TEXT NOT NULL, state TEXT NOT NULL,
 conflicts INTEGER NOT NULL DEFAULT 0, rendition TEXT, rendition_sha256 TEXT,
 extract_head TEXT, register_head TEXT,
 dev INTEGER, ino INTEGER, size INTEGER, mtime_ns INTEGER, ctime_ns INTEGER, last_run REAL,
 PRIMARY KEY(system, path)) WITHOUT ROWID;
CREATE INDEX docs_state ON docs(state);
CREATE INDEX docs_upload ON docs(submission_id);
CREATE INDEX docs_extract ON docs(extract_head);
CREATE INDEX docs_register ON docs(register_head);
"""
# The derived table is the tail of ``DDL``: a ledger that predates it gets exactly these statements
# from ``cohort backfill-docs``, and nothing else about the ledger changes.
DOCS_DDL = DDL[DDL.index("-- Derived (Kata e22r)"):]
# A ledger created before the index gets this one statement from the next writer to open it.
CORRECTION_INDEX = DDL[DDL.index("CREATE INDEX IF NOT EXISTS requests_correction"):].split(";")[0]
# A ledger created before claims gets exactly this table (Kata 527a) from the next writer to open it.
CLAIMS_TABLE = DDL[DDL.index("CREATE TABLE IF NOT EXISTS claims"):].split(";")[0]


# A ledger created before omissions (Kata e3ja) gets exactly these statements from the next writer to open it.
OMISSIONS_DDL = [statement.strip() for statement in
                 DDL[DDL.index("CREATE TABLE IF NOT EXISTS omissions"):DDL.index("-- Derived (Kata e22r)")]
                 .split(";") if statement.strip().startswith("CREATE")]
OMISSIONS_OBJECTS = ("omissions", "omissions_receipt")


def safe(path):
    path = Path(path).absolute()
    require(not validation_scope.has_symlink(path), "unsafe_path")
    return path


def locations(root):
    root = safe(root)
    require(root.is_dir(), "missing_root")
    try:
        rel_home = policy.validate_instance_roots(root)["intake_home"]
    except ValueError as error:
        raise IntakeError(str(error)) from error
    home = safe(root / rel_home)
    return root, home, home / "intake.sqlite3"


def private(path, directory=False):
    path = safe(path)
    try:
        info = path.stat()
    except OSError as error:
        raise IntakeError("missing_store") from error
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600), "not_private")
    return path


def initialize(root):
    root, home, db = locations(root)
    require(not home.exists(), "already_initialized")
    safe(home.parent)
    missing = []
    cursor = home.parent
    while cursor != root and not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    home.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for created in reversed(missing):
        created.chmod(0o700)
        fsync_directory(created.parent)
    home.mkdir(mode=0o700)
    reserve(db)
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("PRAGMA synchronous=FULL")
        c.executescript(f"PRAGMA application_id={APPLICATION_ID}; PRAGMA user_version={SCHEMA};" + DDL)
    fsync_directory(home)
    fsync_directory(home.parent)
    return {"initialized": True, "schema": SCHEMA}


# Cadence (Kata qwtp). A writer pays only the structural check below, once per process for each ledger
# file (``_checked``); the O(ledger) digest and shape verification is ``audit`` (and ``relocate``).
_checked = set()


def forget_checked():
    """Make the next writer in this process check the ledger's structure again (tests, long-lived callers)."""
    _checked.clear()


def check_identity(c):
    """Application identity, SQLite integrity and foreign keys (no row decoding)."""
    require(c.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
            and c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA, "incompatible_store")
    require(c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            and not c.execute("PRAGMA foreign_key_check").fetchall(), "corrupt_store")


def snapshot(c, after=None, limit=None):
    """Every ledger row, read in one pass so a caller can verify it without holding a read lock.

    With ``limit`` only the next ``limit`` requests after correlation ID ``after`` (in ID order) and
    their stage, attempt and replay rows are read, so a caller can walk a large ledger in short
    read transactions without holding it all in memory.
    """
    stages_of, attempts_of, replays_of = {}, {}, {}
    where, args = "", ()
    if limit is None:
        requests = c.execute("SELECT * FROM requests").fetchall()
    else:
        requests = c.execute("SELECT * FROM requests WHERE correlation_id>? ORDER BY correlation_id LIMIT ?",
                             (after or "", limit)).fetchall()
        if not requests:
            return requests, stages_of, attempts_of, replays_of
        where, args = " WHERE correlation_id>? AND correlation_id<=?", (after or "", requests[-1]["correlation_id"])
    for saved in c.execute("SELECT * FROM stages" + where + " ORDER BY correlation_id, ordinal", args):
        stages_of.setdefault(saved["correlation_id"], []).append(saved)
    for attempt in c.execute("SELECT * FROM attempts" + where + " ORDER BY correlation_id, stage_id, cycle, ordinal", args):
        attempts_of.setdefault((attempt["correlation_id"], attempt["stage_id"]), []).append(attempt)
    for replay in c.execute("SELECT correlation_id, stage_id, cycle FROM replays" + where
                            + " ORDER BY correlation_id, stage_id, cycle", args):
        replays_of.setdefault((replay[0], replay[1]), []).append(replay[2])
    return requests, stages_of, attempts_of, replays_of


STATUSES = {"staged", "running", "retryable", "blocked", "dead-letter", "succeeded", "return-pending"}


def check_request(row, shape, root, stages_of, attempts_of, replays_of, artifact):
    """Every check on one saved request's identity, stages, artifacts, attempts and replays.

    ``shape`` is its validated (correlation ID, correction parent, stage IDs); ``artifact(text,
    stored_sha256)`` proves one saved intent or evidence. Used by ``verify_page``, the one copy of the rules.
    """
    correlation_id, correction_of, stage_ids = shape
    require(row["root"] == str(root) and correlation_id == row["correlation_id"]
            and correction_of == row["correction_of"], "corrupt_request")
    stages = stages_of.get(row["correlation_id"], [])
    require(len(stages) == len(stage_ids), "corrupt_stage")
    for ordinal, (stage_id, saved) in enumerate(zip(stage_ids, stages)):
        require(saved["ordinal"] == ordinal and saved["stage_id"] == stage_id
                and saved["status"] in STATUSES
                and type(saved["cycle"]) is int and saved["cycle"] >= 0, "corrupt_stage")
        for key in ("intent", "evidence"):
            raw = saved[key]
            require((raw is None) == (saved[key + "_sha256"] is None), "corrupt_artifact")
            if raw is not None:
                artifact(raw, saved[key + "_sha256"])
        require(saved["status"] not in {"succeeded", "return-pending"}
                or (saved["intent"] is not None and saved["evidence"] is not None), "corrupt_stage")
        for attempt in attempts_of.get((row["correlation_id"], stage_id), []):
            require(0 <= attempt["cycle"] <= saved["cycle"] and attempt["ordinal"] >= 1
                    and (attempt["outcome"] in {None, "succeeded", "failed", "return-pending"})
                    and ((attempt["ended"] is None) == (attempt["outcome"] is None)), "corrupt_attempt")
        require(replays_of.get((row["correlation_id"], stage_id), []) == list(range(1, saved["cycle"] + 1)), "corrupt_replay")


class PageMemo:
    """What ``verify_page`` has already proven, keyed by SHA-256 digests (no raw bytes retained).

    A digest names exactly one byte string, and ``verify_page`` always hashes the bytes in hand and
    compares that with the stored digest before it consults the memo, so a rewritten row is a miss
    or a refusal. Only bytes that matched their stored digest and decoded are recorded, and
    nothing is recorded once ``limit`` entries are held (the rest are checked every pass).
    """

    def __init__(self, limit=1_000_000):
        self.limit, self.requests, self.artifacts, self.layouts = limit, {}, set(), {}

    def __len__(self):
        return len(self.requests) + len(self.artifacts)

    def clear(self):
        self.requests, self.artifacts, self.layouts = {}, set(), {}


def verify_page(rows, root, memo):
    """Verify one page of ``snapshot(c, after, limit)``; returns each request's stage layout.

    The layout is a tuple of (stage ID, kind, operation) per stage, from the validated request.
    Every check runs; a digest-keyed ``memo`` may stand in for work already proven, and failures
    are never recorded.
    """
    requests, stages_of, attempts_of, replays_of = rows

    def artifact(raw, stored):
        require(isinstance(raw, str), "corrupt_artifact")
        data = raw.encode()
        proven = digest(data)
        if proven != stored or stored not in memo.artifacts:
            require(proven == stored and isinstance(decode(data), dict), "corrupt_artifact")
            if len(memo) < memo.limit:
                memo.artifacts.add(stored)

    layouts = []
    for row in requests:
        raw, stored = row["raw"], row["request_sha256"]
        # The byte contract of ``decode_request``, before the bytes are hashed: a TEXT or oversized
        # value is a refusal, not a crash.
        require(isinstance(raw, bytes) and 0 < len(raw) <= 1024 * 1024, "request_budget")
        proven = digest(raw)
        known = memo.requests.get(proven) if proven == stored else None
        if known is None:
            correlation_id, correction_of, layout = request_layout(raw)
            require(proven == stored, "corrupt_request")
            layout = memo.layouts.setdefault(layout, layout)
            known = (correlation_id, correction_of, layout)
            if len(memo) < memo.limit:
                memo.requests[proven] = known
        correlation_id, correction_of, layout = known
        check_request(row, (correlation_id, correction_of, tuple(stage[0] for stage in layout)), root,
                      stages_of, attempts_of, replays_of, artifact)
        layouts.append(layout)
    return layouts


AUDIT_PAGE = 5000  # requests per short read transaction of a full verification


def validate(c, root):
    """Full O(ledger) validation: ``check_identity``, then every request's digests and shape.

    Read in keyset pages, each in its own short read transaction and verified after it ends, so
    memory is a page and no read lock is held across digest work. Nothing is retained between
    pages (each page gets a fresh ``PageMemo(limit=0)``), so every
    digest is computed afresh and memory stays a page.
    """
    check_identity(c)
    after, count = None, 0
    while True:
        c.execute("BEGIN")
        try:
            rows = snapshot(c, after, AUDIT_PAGE)
        finally:
            c.execute("COMMIT")
        if not rows[0]:
            return count
        verify_page(rows, root, PageMemo(limit=0))
        count += len(rows[0])
        after = rows[0][-1]["correlation_id"]


def audit(root):
    """Read-only full verification of the intake ledger; raises the first ``corrupt_*`` refusal.

    Takes no writer lock and writes nothing, so it can run beside a live run. It is the one check
    of every stored digest and every request, stage, attempt and replay rule (what each writer
    used to repeat per process); each page is consistent, the pass as a whole is not one snapshot.
    """
    root, home, db = locations(root)
    private(home, True)
    private(db)
    try:
        c = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    except sqlite3.Error as error:
        raise IntakeError("ledger_unavailable") from error
    with closing(c):
        c.row_factory = sqlite3.Row
        try:
            requests = validate(c, root)
        except sqlite3.OperationalError as error:
            raise IntakeError("ledger_unavailable") from error
        except sqlite3.DatabaseError as error:
            raise IntakeError("corrupt_store") from error
    return {"audited": True, "requests": requests}


LOCK_WAIT_ENV = "LIBRARIAN_INTAKE_LOCK_WAIT_SECONDS"
# Seconds a writer waits for the ledger lock, and for SQLite readers to finish, before
# the retryable ``ledger_busy`` outcome.
LOCK_WAIT_SECONDS = 30.0


def lock_wait(wait=None):
    """The bounded wait: an explicit value, else the environment override, else the default.

    Every source passes the same finite 0-3600 second check, so no value can wait forever.
    """
    configured = wait if wait is not None else os.environ.get(LOCK_WAIT_ENV)
    if configured is None:
        return LOCK_WAIT_SECONDS
    try:
        value = float(configured)
    except (TypeError, ValueError) as error:
        raise IntakeError("invalid_lock_wait") from error
    require(math.isfinite(value) and 0 <= value <= 3600, "invalid_lock_wait")
    return value


def _busy(error):
    """True for SQLite's transient BUSY/LOCKED outcomes, which a retry can resolve."""
    return isinstance(error, sqlite3.OperationalError) and (
        getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


def _acquire(fd, wait):
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as error:
            if time.monotonic() >= deadline:
                raise LedgerBusy() from error
            time.sleep(random.uniform(0.02, 0.1))


def _check_structure(c, db, root):
    """Application identity always; SQLite integrity, foreign keys and the bound host path once per
    process per file.

    The file is identified by path, device and inode, so a replaced or restored file is checked
    again. A failed check is never remembered.
    """
    info = os.stat(db, follow_symlinks=False)
    key = (str(db), info.st_dev, info.st_ino)
    if key in _checked:
        require(c.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
                and c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA, "incompatible_store")
        return
    check_identity(c)
    # A ledger bound to another host path is refused until ``relocate`` rebinds it.
    require(c.execute("SELECT 1 FROM requests WHERE root!=? LIMIT 1", (str(root),)).fetchone() is None,
            "corrupt_request")
    _checked.add(key)


@contextmanager
def locked(root, wait=None):
    root, home, db = locations(root)
    seconds = lock_wait(wait)
    private(home, True)
    private(db)
    lock = home / "writer.lock"
    safe(lock)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    c = None
    try:
        try:
            private(lock)
            _acquire(fd, seconds)
            c = sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=seconds)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA synchronous=FULL")
            _check_structure(c, db, root)
            present = {row[0] for row in c.execute(
                "SELECT name FROM sqlite_master WHERE name IN ('requests_correction','claims',"
                "'omissions','omissions_receipt')")}
            if present != {"requests_correction", "claims", *OMISSIONS_OBJECTS}:
                with c:
                    c.execute(CORRECTION_INDEX)
                    c.execute(CLAIMS_TABLE)
                    for statement in OMISSIONS_DDL:
                        c.execute(statement)
        except sqlite3.Error as error:
            raise (LedgerBusy() if _busy(error) else IntakeError("corrupt_store")) from error
        try:
            # A failure after the check is an unavailable ledger, not a corrupt one.
            yield c
        except sqlite3.Error as error:
            raise (LedgerBusy() if _busy(error) else IntakeError("ledger_unavailable")) from error
    finally:
        if c is not None:
            c.close()
        os.close(fd)


def summary(c, correlation):
    row = c.execute("SELECT * FROM requests WHERE correlation_id=?", (correlation,)).fetchone()
    require(row is not None, "unknown_request")
    stages = []
    for s in c.execute("SELECT * FROM stages WHERE correlation_id=? ORDER BY ordinal", (correlation,)):
        attempts = [dict(a) for a in c.execute("SELECT * FROM attempts WHERE correlation_id=? AND stage_id=? ORDER BY cycle,ordinal", (correlation, s["stage_id"]))]
        stages.append({"id": s["stage_id"], "status": s["status"], "cycle": s["cycle"],
                       "evidence": decode(s["evidence"].encode()) if s["evidence"] else None,
                       "attempts": attempts})
    return {"correlation_id": correlation, "correction_of": row["correction_of"],
            "request_sha256": row["request_sha256"], "stages": stages,
            "complete": all(s["status"] == "succeeded" for s in stages)}


def stage(root, raw):
    value = decode_request(raw)
    correlation = value["correlation_id"]
    with locked(root) as c:
        prior = c.execute("SELECT raw FROM requests WHERE correlation_id=?", (correlation,)).fetchone()
        if prior:
            require(prior["raw"] == raw, "correlation_conflict")
        else:
            if value["correction_of"]:
                require(c.execute("SELECT 1 FROM requests WHERE correlation_id=?", (value["correction_of"],)).fetchone() is not None, "unknown_correction_parent")
            with c:
                c.execute("INSERT INTO requests VALUES (?,?,?,?,?)", (correlation, value["correction_of"], raw, digest(raw), str(safe(root))))
                c.executemany("INSERT INTO stages(correlation_id,stage_id,ordinal,status) VALUES (?,?,?,'staged')", [(correlation, s["id"], i) for i, s in enumerate(value["stages"])])
                if value["correction_of"]:
                    docs.repoint(c, value["correction_of"], correlation)
        return summary(c, correlation)


def stage_many(root, raws):
    """``stage`` for many requests under one ledger lock and one commit; one result per request, in order.

    Each result is the request's summary, or the ``IntakeError`` that ``stage`` would have raised for it
    alone (an invalid request, a correlation ID already staged with other bytes, an unknown correction
    parent); a refused request writes nothing and never blocks the others. The accepted requests
    are inserted in one transaction, so a crash leaves all of them or none. A request repeated within
    ``raws`` is staged once. A busy or unavailable ledger raises, with nothing written.
    """
    results, accepted, seen = [None] * len(raws), [], {}
    with locked(root) as c:
        for index, raw in enumerate(raws):
            try:
                value = decode_request(raw)
                correlation = value["correlation_id"]
                prior = c.execute("SELECT raw FROM requests WHERE correlation_id=?", (correlation,)).fetchone()
                if prior is None and correlation in seen:
                    prior = (seen[correlation],)
                if prior:
                    require(prior[0] == raw, "correlation_conflict")
                    continue
                parent = value["correction_of"]
                if parent:
                    require(parent in seen or c.execute("SELECT 1 FROM requests WHERE correlation_id=?",
                                                        (parent,)).fetchone() is not None,
                            "unknown_correction_parent")
                seen[correlation] = raw
                accepted.append((raw, value))
            except IntakeError as error:
                results[index] = error
        if accepted:
            home = str(safe(root))
            with c:
                for raw, value in accepted:
                    correlation = value["correlation_id"]
                    c.execute("INSERT INTO requests VALUES (?,?,?,?,?)",
                              (correlation, value["correction_of"], raw, digest(raw), home))
                    c.executemany("INSERT INTO stages(correlation_id,stage_id,ordinal,status) VALUES (?,?,?,'staged')",
                                  [(correlation, s["id"], i) for i, s in enumerate(value["stages"])])
                    if value["correction_of"]:
                        docs.repoint(c, value["correction_of"], correlation)
        for index, raw in enumerate(raws):
            if results[index] is None:
                results[index] = summary(c, decode_request(raw)["correlation_id"])
    return results


def request_json(root, correlation_id, stages, correction_of=None):
    """The bytes of a version-1 request of ``stages`` under the instance policy."""
    return json.dumps({
        "version": 1, "correlation_id": correlation_id, "correction_of": correction_of,
        "policy": {"version": 1, "sha256": policy.for_root(root)[1]},
        "retry": {"max_attempts": 3, "backoff_seconds": 0},
        "stages": stages,
    }).encode()


def stage_request(root, correlation_id, stages, correction_of=None):
    """Stage a version-1 request of ``stages`` under the instance policy; return its summary."""
    return stage(root, request_json(root, correlation_id, stages, correction_of))


def inspect(root, correlation_id):
    with locked(root) as c:
        return summary(c, correlation_id)


def _known(read, *args):
    try:
        return read(*args)
    except IntakeError as error:
        if error.code != "unknown_request":
            raise
        return None


def find(root, correlation_id):
    """``inspect``, or None when no such request was staged."""
    return _known(inspect, root, correlation_id)


def find_head(root, correlation_id, heads=None):
    """``head`` (through a shared ``Heads`` index when given), or None when no such request was staged."""
    return _known(heads.head if heads is not None else head, root, correlation_id)


def next_correction(root, base):
    """The first unused ``{base}-c{n}`` correlation ID."""
    number = 1
    while _known(request, root, f"{base}-c{number}") is not None:
        number += 1
    return f"{base}-c{number}"


def head(root, correlation_id):
    """Summary of the newest request in ``correlation_id``'s correction chain."""
    with locked(root) as c:
        current, seen = correlation_id, {correlation_id}
        require(c.execute("SELECT 1 FROM requests WHERE correlation_id=?", (current,)).fetchone()
                is not None, "unknown_request")
        while True:
            children = [r[0] for r in c.execute(
                "SELECT correlation_id FROM requests WHERE correction_of=?", (current,))]
            if not children:
                return summary(c, current)
            require(len(children) == 1 and children[0] not in seen, "ambiguous_correction")
            current = children[0]
            seen.add(current)


class Heads:
    """Newest request of a correction chain, without scanning the ledger for every lookup.

    ``head`` answers exactly like ``store.head``. Correction links are read once and then
    extended, under the ledger lock, with only the requests added since (by row id: requests
    are never deleted, so a smaller highest row id means a different ledger and resets the
    index). A run that follows thousands of chains therefore reads the links once, not once
    per chain.
    """

    def __init__(self):
        self._top, self._children = 0, {}

    def _extend(self, c):
        top = c.execute("SELECT max(rowid) FROM requests").fetchone()[0] or 0
        if top < self._top:
            self._top, self._children = 0, {}
        for child, parent in c.execute("SELECT correlation_id, correction_of FROM requests "
                                       "WHERE rowid>? AND correction_of IS NOT NULL", (self._top,)):
            self._children.setdefault(parent, []).append(child)
        self._top = top

    def resolve(self, c, correlation_id):
        """The newest request of ``correlation_id``'s chain on an open ledger; None when it is absent."""
        self._extend(c)
        if c.execute("SELECT 1 FROM requests WHERE correlation_id=?", (correlation_id,)).fetchone() is None:
            return None
        current, seen = correlation_id, {correlation_id}
        while True:
            children = self._children.get(current, [])
            if not children:
                return current
            require(len(children) == 1 and children[0] not in seen, "ambiguous_correction")
            current = children[0]
            seen.add(current)

    def find_many(self, root, correlation_ids):
        """``find_head`` for many IDs under one ledger lock: per ID the head's summary, None when no such
        request was staged, or the ``IntakeError`` (an ambiguous chain) that ``head`` would raise for it."""
        found = []
        with locked(root) as c:
            for correlation_id in correlation_ids:
                try:
                    current = self.resolve(c, correlation_id)
                    found.append(None if current is None else summary(c, current))
                except IntakeError as error:
                    found.append(error)
        return found

    def head(self, root, correlation_id):
        with locked(root) as c:
            self._extend(c)
            current, seen = correlation_id, {correlation_id}
            require(c.execute("SELECT 1 FROM requests WHERE correlation_id=?", (current,)).fetchone()
                    is not None, "unknown_request")
            while True:
                children = self._children.get(current, [])
                if not children:
                    return summary(c, current)
                require(len(children) == 1 and children[0] not in seen, "ambiguous_correction")
                current = children[0]
                seen.add(current)


def correlation_ids(root):
    """Every staged correlation ID, without building a summary of each request."""
    with locked(root) as c:
        return {r[0] for r in c.execute("SELECT correlation_id FROM requests")}


def request(root, correlation_id):
    """The exact staged request, decoded."""
    with locked(root) as c:
        row = c.execute("SELECT raw FROM requests WHERE correlation_id=?", (correlation_id,)).fetchone()
        require(row is not None, "unknown_request")
        return decode_request(row["raw"])


def list_requests(root, state=None):
    with locked(root) as c:
        rows = [summary(c, r[0]) for r in c.execute("SELECT correlation_id FROM requests ORDER BY correlation_id")]
        return [r for r in rows if state is None or any(s["status"] == state for s in r["stages"])]


def relocate(root):
    """Update bound root in intake requests after an explicit host-path relocation."""
    root, home, db = locations(root)
    if not db.exists():
        return {"relocated": False, "updated_requests": 0}
    private(home, True)
    private(db)
    lock = home / "writer.lock"
    safe(lock)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    c = None
    try:
        private(lock)
        fcntl.flock(fd, fcntl.LOCK_EX)
        c = sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA synchronous=FULL")
        require(c.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
                and c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA, "incompatible_store")
        require(c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                and not c.execute("PRAGMA foreign_key_check").fetchall(), "corrupt_store")
        require(not c.execute("SELECT 1 FROM stages WHERE status='running'").fetchone(), "active_stage_during_relocation")
        with c:
            cursor = c.execute("UPDATE requests SET root=? WHERE root!=?", (str(root), str(root)))
            updated = cursor.rowcount
        validate(c, root)
        return {"relocated": bool(updated), "updated_requests": updated}
    finally:
        if c is not None:
            c.close()
        os.close(fd)
