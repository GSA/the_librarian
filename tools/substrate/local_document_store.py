"""The ``local`` DocumentStore backend: retained originals, versions and catalog records, unchanged.

It wraps the existing code and adds no storage. Retained bytes are written by ``tools.intake.upload``
(a private file under the first original root, its provenance sidecar, a durable ledger stage and a catalog
receipt). Versions are the catalog's current ``A-upload-<submission>-original`` artifacts. A correction
(``supersedes``) is intake's ``correction_of``: the catalog records it as a ``version-of`` relationship from the
new original to the one it replaces, and that relationship is the supersession chain. Integrity re-hashing is
``tools.context_index.integrity``; the change feed reads the catalog's own revision history.

Identities: a version ID is the original's artifact ID, and a document ID is the version ID of the first
version in its chain, so both are derived from the catalog and survive a restore. Nothing here reads
document text except ``read``, which returns the retained bytes.
"""
import hashlib
import json
from pathlib import Path
import re
import tempfile

from tools.catalog import pins
from tools.context_index import integrity
from tools.intake import upload
from tools.intake.contracts import IntakeError
from tools.substrate.errors import (
    CURSOR_EXPIRED, DIGEST_MISMATCH, DocumentStoreFailure, INTEGRITY_MISMATCH, INVALID_PROVENANCE,
    SUPERSESSION_REFUSED, UNKNOWN_DOCUMENT, UNKNOWN_VERSION)
from tools.substrate.values import ChangePage, Version

VERSION_ID = re.compile(r"A-upload-(?P<sid>[a-zA-Z0-9][a-zA-Z0-9-]*)-original")
CURSOR = re.compile(r"(?P<store>[0-9a-f-]{36}):(?P<revision>[0-9]+):(?P<ordinal>-?[0-9]+)")
REQUIRED = ("submission_id", "name", "format", "actor", "reason")
ORIGIN = ("origin_kind", "origin_system", "origin_locator", "origin_version")
AMBIGUOUS = "ambiguous-chain"


def _version_id(submission_id):
    return upload.submission_ids(submission_id)[0]


class LocalDocumentStore:
    name = "local"

    def __init__(self, root):
        self.root = Path(root)

    # -- port ---------------------------------------------------------------------------------------------

    def put(self, content, *, expected_sha256, provenance):
        if hashlib.sha256(content).hexdigest() != expected_sha256:
            raise DocumentStoreFailure(DIGEST_MISMATCH)
        missing = [key for key in REQUIRED if not isinstance(provenance.get(key), str)]
        if missing:
            raise DocumentStoreFailure(INVALID_PROVENANCE, "Missing provenance: " + ", ".join(missing))
        try:
            version_id = _version_id(provenance["submission_id"])
            supersedes = provenance.get("supersedes")
            correction = self._submission_of(supersedes)
            value = upload.descriptor(
                submission_id=provenance["submission_id"], format_name=provenance["format"],
                name=provenance["name"], actor=provenance["actor"], reason=provenance["reason"],
                correction_of=correction, expected_sha256=expected_sha256,
                **{key: provenance.get(key) for key in ORIGIN})
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory).resolve() / "content"
                path.write_bytes(content)
                path.chmod(0o600)
                ack = upload.submit(self.root, path, value,
                                    guard=lambda: self._check_successor(supersedes, version_id))
        except IntakeError as error:
            raise DocumentStoreFailure(error.code) from error
        if ack["receipt"]["state"] != "committed":
            raise DocumentStoreFailure("receipt-" + ack["receipt"]["state"])
        return self.get_version(ack["records"]["artifact_id"])

    def versions(self, document_id):
        with pins.snapshot(self.root, write=False) as snapshot:
            chain = self._chain(snapshot, document_id)
            return [self._version(snapshot, version_id, document_id) for version_id in chain]

    def get_version(self, version_id):
        with pins.snapshot(self.root, write=False) as snapshot:
            return self._version(snapshot, version_id)

    def read(self, version_id):
        with pins.snapshot(self.root, write=False) as snapshot:
            data = self._artifact(snapshot, version_id)
        try:
            return integrity.read_verified(self.root, data["path"])
        except integrity.IntegrityMismatch as error:
            raise DocumentStoreFailure(INTEGRITY_MISMATCH, str(error)) from error

    def mark_superseded(self, version_id, superseded_by):
        """Local supersession is written when the successor is put with ``supersedes``, because intake's
        correction chain is immutable once staged. This confirms an existing link and never writes."""
        with pins.snapshot(self.root, write=False) as snapshot:
            old = self._version(snapshot, version_id)
            new = self._version(snapshot, superseded_by)
            if old.document_id != new.document_id or old.superseded_by != new.version_id:
                raise DocumentStoreFailure(SUPERSESSION_REFUSED)
            return old

    def verify_integrity(self, version_id):
        try:
            self.read(version_id)
        except DocumentStoreFailure as error:
            if error.code == INTEGRITY_MISMATCH:
                return False
            raise
        return True

    def changes(self, cursor=None, *, limit=1000):
        """Original artifacts written to the catalog after ``cursor`` (``<store id>:<revision>:<ordinal>``),
        each with the version it corrected. A cursor from another store, one past the catalog head or a
        malformed one is ``cursor-expired``."""
        with pins.snapshot(self.root, write=False) as snapshot:
            state = snapshot.state
            revision, ordinal = 0, -1
            if cursor is not None:
                found = CURSOR.fullmatch(cursor)
                if found is None or found["store"] != state["store_id"]:
                    raise DocumentStoreFailure(CURSOR_EXPIRED)
                revision, ordinal = int(found["revision"]), int(found["ordinal"])
                # A cursor is the start, or the position of a version this feed emitted: anything else
                # (past the head, or between writes) is not a place the store can resume from.
                if (revision, ordinal) != (0, -1) and snapshot.connection.execute(
                        "SELECT 1 FROM versions WHERE revision=? AND ordinal=?", (revision, ordinal)).fetchone() is None:
                    raise DocumentStoreFailure(CURSOR_EXPIRED)
            rows = snapshot.connection.execute(
                "SELECT revision, ordinal, record_id FROM versions "
                "WHERE (revision>? OR (revision=? AND ordinal>?)) AND record_id LIKE 'A-upload-%' "
                "AND json_extract(payload,'$.kind')='artifact' AND json_extract(payload,'$.data.role')='original' "
                "ORDER BY revision, ordinal LIMIT ?", (revision, revision, ordinal, max(1, limit))).fetchall()
            ids = [row[2] for row in rows if VERSION_ID.fullmatch(row[2])]
            parents = snapshot.version_parents(ids)
            changed = []
            for version_id in ids:
                for found in (version_id, *parents.get(version_id, [])):
                    if found not in changed:
                        changed.append(found)
            last = (rows[-1][0], rows[-1][1]) if rows else (revision, ordinal)
            return ChangePage(tuple(changed), f"{state['store_id']}:{last[0]}:{last[1]}")

    def audit_integrity(self, *, workers=integrity.WORKERS, limit=1000):
        return integrity.audit(self.root, workers=workers, limit=limit)

    # -- local file entry points (intake and cohort read files; they never hold the bytes twice) -----------

    def submit_file(self, path, descriptor, *, known=None):
        """``upload.submit``: stage, publish and register one file; returns intake's acknowledgment."""
        return upload.submit(self.root, path, descriptor, known=known)

    def stage_files(self, items, known=None):
        """``upload.stage_submissions``: one ledger commit for a chunk of ``(path, descriptor)``."""
        return upload.stage_submissions(self.root, items, known=known)

    # -- catalog reads ------------------------------------------------------------------------------------

    def _artifact(self, snapshot, version_id):
        if VERSION_ID.fullmatch(version_id or "") is None:
            raise DocumentStoreFailure(UNKNOWN_VERSION)
        text = snapshot.texts([version_id]).get(version_id)
        record = None if text is None else json.loads(text)
        if record is None or record["kind"] != "artifact" or record["data"]["role"] != "original":
            raise DocumentStoreFailure(UNKNOWN_VERSION)
        return record["data"]

    def _version(self, snapshot, version_id, document_id=None):
        data = self._artifact(snapshot, version_id)
        children = snapshot.version_children([version_id]).get(version_id, [])
        if len(children) > 1:
            raise DocumentStoreFailure(AMBIGUOUS)
        return Version(version_id=version_id, document_id=document_id or self._root(snapshot, version_id),
                       sha256=data["sha256"], size=data["bytes"], superseded_by=children[0] if children else None)

    @staticmethod
    def _root(snapshot, version_id):
        seen = {version_id}
        while True:
            parents = snapshot.version_parents([version_id]).get(version_id, [])
            if not parents:
                return version_id
            if len(parents) > 1 or parents[0] in seen:
                raise DocumentStoreFailure(AMBIGUOUS)
            version_id = parents[0]
            seen.add(version_id)

    def _chain(self, snapshot, document_id):
        try:
            self._artifact(snapshot, document_id)
        except DocumentStoreFailure:
            raise DocumentStoreFailure(UNKNOWN_DOCUMENT) from None
        if snapshot.version_parents([document_id]).get(document_id):
            raise DocumentStoreFailure(UNKNOWN_DOCUMENT)  # a later version, not the document's identity
        chain, current = [document_id], document_id
        while True:
            children = snapshot.version_children([current]).get(current, [])
            if not children:
                return chain
            if len(children) > 1 or children[0] in chain:
                raise DocumentStoreFailure(AMBIGUOUS)
            chain.append(children[0])
            current = children[0]

    @staticmethod
    def _submission_of(supersedes):
        """The submission ID a new version corrects; None when it corrects nothing."""
        if supersedes is None:
            return None
        found = VERSION_ID.fullmatch(supersedes)
        if found is None:
            raise DocumentStoreFailure(UNKNOWN_VERSION)
        return found["sid"]

    def _check_successor(self, supersedes, version_id):
        """Refuse a second successor for a version. Runs under intake's upload lock, so two puts cannot both
        pass it; resubmitting the existing successor is allowed."""
        if supersedes is None:
            return
        with pins.snapshot(self.root, write=False) as snapshot:
            old = self._version(snapshot, supersedes)
        if old.superseded_by not in (None, version_id):
            raise DocumentStoreFailure(SUPERSESSION_REFUSED)
