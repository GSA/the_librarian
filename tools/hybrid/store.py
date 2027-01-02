"""The derived vector store beside the index (Kata bdq2).

``<index>.vectors.sqlite3`` holds passage vectors keyed by ``(embedding fingerprint, SHA-256 of the embedded text)``.
It is derived and rebuildable: deleting it loses only embeddings, never an authority store, a catalog receipt, a
review or the lexical index. Publishing a new index never touches it. ``sync`` embeds only texts that have no
vector under the current fingerprint, so an unchanged document (same source hash and unit) costs no call and a
text repeated anywhere costs one. A fingerprint change leaves the old vectors readable as *stale* until the new
sync completes, then drops them.
"""
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
import json
from pathlib import Path
import sqlite3

from tools.hybrid import passages as unit
from tools.intake.throttle import Limiter
from tools.hybrid.providers import EmbeddingFailure, embed_normalized

SCHEMA = 1
APPLICATION_ID = 0x4C564543
DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE documents (path TEXT PRIMARY KEY, source_hash TEXT NOT NULL, unit TEXT NOT NULL,
                        level TEXT NOT NULL);
CREATE TABLE passages (path TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE, locator TEXT NOT NULL,
                       line_start INTEGER NOT NULL, line_end INTEGER NOT NULL, content_sha256 BLOB NOT NULL,
                       PRIMARY KEY (path, locator));
CREATE INDEX passages_content ON passages(content_sha256);
CREATE TABLE vectors (fingerprint BLOB NOT NULL, content_sha256 BLOB NOT NULL, vector BLOB NOT NULL,
                      PRIMARY KEY (fingerprint, content_sha256)) WITHOUT ROWID;
"""
OVERHEAD = {"vector_row": 72, "passage_row": 320}  # bytes beyond the vector itself, measured on synthetic data


def store_path(db):
    db = Path(db)
    return db.with_name(db.stem + ".vectors" + db.suffix)


def unit_name(config):
    return f"passages-v1:{config.max_chars}"


def vector_bytes(config):
    return config.dimension * (1 if config.dtype == "int8" else 4)


def pack(vector, dtype):
    if dtype == "int8":
        return bytes((max(-127, min(127, round(item * 127))) & 0xFF) for item in vector)
    return array("f", vector).tobytes()


def unpack(blob, dtype):
    if dtype == "int8":
        return array("b", blob)
    found = array("f")
    found.frombytes(blob)
    return found


def _open(path, create):
    if not create and not Path(path).is_file():
        return None
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    if connection.execute("PRAGMA application_id").fetchone()[0] == 0 and not connection.execute(
            "SELECT 1 FROM sqlite_master").fetchone():
        if not create:
            connection.close()
            return None
        connection.executescript(DDL)
        connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version={SCHEMA}")
        connection.commit()
    if (connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
            or connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA):
        connection.close()
        raise EmbeddingFailure("store-invalid", f"not a vector store of this version: {Path(path).name}")
    return connection


@contextmanager
def writable(db):
    with closing(_open(store_path(db), True)) as connection:
        yield connection


@contextmanager
def readable(db):
    """The store read-only (or None when it does not exist)."""
    path = store_path(db)
    if not path.is_file():
        yield None
        return
    with closing(_open(path, False)) as connection:
        yield connection


def index_documents(connection, config):
    """``{path: (source hash, level)}`` of the documents the scope embeds."""
    return {path: (source, level) for path, source, level in unit.documents(connection, config.scope)}


def readiness(index_connection, store, config):
    """Vector readiness of ``store`` against the published index under ``config`` (body-free counts).

    ``ready`` needs every in-scope document planned under the current unit and source hash and every passage to
    hold a vector under the current fingerprint; ``stale_vectors`` counts vectors of other fingerprints."""
    wanted = index_documents(index_connection, config)
    report = {"fingerprint": config.fingerprint, "provider": config.kind, "model": config.model,
              "dimension": config.dimension, "dtype": config.dtype, "scope": config.scope,
              "documents_in_scope": len(wanted), "documents_embedded": 0, "documents_pending": len(wanted),
              "passages": 0, "passages_embedded": 0, "passages_pending": 0, "stale_vectors": 0}
    if store is None:
        report.update(ready=False, store="absent")
        return report
    current, fingerprint = unit_name(config), bytes.fromhex(config.fingerprint)
    held = {row[0]: (row[1], row[2]) for row in store.execute("SELECT path,source_hash,unit FROM documents")}
    planned = sum(1 for path, (source, _) in wanted.items() if held.get(path) == (source, current))
    total = store.execute("SELECT count(*) FROM passages").fetchone()[0]
    pending = store.execute(
        "SELECT count(*) FROM passages p WHERE NOT EXISTS (SELECT 1 FROM vectors v WHERE v.fingerprint=? "
        "AND v.content_sha256=p.content_sha256)", (fingerprint,)).fetchone()[0]
    extra = len(set(held) - set(wanted))
    report.update(documents_embedded=planned, documents_pending=len(wanted) - planned, passages=total,
                  passages_embedded=total - pending, passages_pending=pending, store="present",
                  stale_vectors=store.execute("SELECT count(*) FROM vectors WHERE fingerprint<>?",
                                              (fingerprint,)).fetchone()[0])
    report["ready"] = not report["documents_pending"] and not pending and not extra
    return report


def sync(index_connection, db, config, provider, *, limit_calls=None, progress=None):
    """Embed what is missing and bring the store to the published index. Returns body-free counts.

    Documents whose source hash and unit match the store are skipped without reading their sections. A
    changed or new document is re-planned; its passages are embedded only when their text has no vector under the
    fingerprint. ``limit_calls`` stops before exceeding that many embedding calls (the report says so)."""
    wanted = index_documents(index_connection, config)
    current, fingerprint = unit_name(config), bytes.fromhex(config.fingerprint)
    counts = {"documents_planned": 0, "documents_unchanged": 0, "documents_removed": 0, "passages_new": 0,
              "vectors_reused": 0, "vectors_written": 0, "embedding_calls": 0, "stopped": None}
    with writable(db) as store:
        held = {row["path"]: (row["source_hash"], row["unit"], row["level"]) for row in store.execute(
            "SELECT path,source_hash,unit,level FROM documents")}
        for path in sorted(set(held) - set(wanted)):
            store.execute("DELETE FROM documents WHERE path=?", (path,))
            counts["documents_removed"] += 1
        for path, (source, level) in wanted.items():
            if held.get(path) == (source, current, level):
                counts["documents_unchanged"] += 1
                continue
            store.execute("DELETE FROM documents WHERE path=?", (path,))
            store.execute("INSERT INTO documents VALUES (?,?,?,?)", (path, source, current, level))
            for item in unit.document_passages(index_connection, path, config.max_chars):
                store.execute("INSERT OR REPLACE INTO passages VALUES (?,?,?,?,?)", (
                    path, item["locator"], item["line_start"], item["line_end"],
                    bytes.fromhex(item["content_sha256"])))
            counts["documents_planned"] += 1
        store.commit()
        missing = _missing(store, fingerprint, index_connection, config)
        counts["passages_new"] = len(missing)
        counts["vectors_reused"] = store.execute(
            "SELECT count(*) FROM passages p JOIN vectors v ON v.content_sha256=p.content_sha256 AND v.fingerprint=?",
            (fingerprint,)).fetchone()[0]
        batches = [missing[start:start + config.batch_size] for start in range(0, len(missing), config.batch_size)]
        if limit_calls is not None and len(batches) > limit_calls:
            batches, counts["stopped"] = batches[:limit_calls], "call-limit"
        workers = max(1, min(config.concurrency, len(batches)))
        gate = Limiter(workers, adaptive=True).gating(provider) if hasattr(provider, "gate") else nullcontext(provider)
        with gate as embedder, ThreadPoolExecutor(max_workers=workers) as pool:
            work = [pool.submit(embed_normalized, embedder, [text for _, text in batch]) for batch in batches]
            try:
                for batch, future in zip(batches, work):
                    vectors = future.result()
                    counts["embedding_calls"] += 1
                    for (sha, _), vector in zip(batch, vectors):
                        store.execute("INSERT OR REPLACE INTO vectors VALUES (?,?,?)",
                                      (fingerprint, sha, pack(vector, config.dtype)))
                    store.commit()
                    counts["vectors_written"] += len(batch)
                    if progress:
                        progress(counts)
            except BaseException:
                for future in work:
                    future.cancel()
                raise
        if counts["stopped"] is None:
            store.execute("DELETE FROM vectors WHERE fingerprint<>? OR content_sha256 NOT IN "
                          "(SELECT content_sha256 FROM passages)", (fingerprint,))
        store.execute("INSERT OR REPLACE INTO meta VALUES ('fingerprint',?)", (config.fingerprint,))
        store.execute("INSERT OR REPLACE INTO meta VALUES ('identity',?)", (json.dumps(config.identity()),))
        store.commit()
    return counts


def _missing(store, fingerprint, index_connection, config):
    """``[(content hash, text)]`` of distinct passages that hold no vector under ``fingerprint``."""
    pending = {}
    for row in store.execute(
            "SELECT p.path,p.content_sha256 FROM passages p WHERE NOT EXISTS "
            "(SELECT 1 FROM vectors v WHERE v.fingerprint=? AND v.content_sha256=p.content_sha256) ORDER BY p.path",
            (fingerprint,)):
        pending.setdefault(row["path"], set()).add(bytes(row["content_sha256"]))
    found, seen = [], set()
    for path, hashes in pending.items():
        for item in unit.document_passages(index_connection, path, config.max_chars):
            sha = bytes.fromhex(item["content_sha256"])
            if sha in hashes and sha not in seen:
                seen.add(sha)
                found.append((sha, item["text"]))
    return found
