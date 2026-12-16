"""A synthetic in-memory ``DocumentStore`` that stands in for a document bank (named ``docbank``) in tests.

Handles are ULID-shaped strings that differ on every seed, as a re-seeded bank's do. ``tamper`` changes a
retained blob the way a damaged bank would. Only synthetic bytes pass through it."""
import hashlib

from tools.substrate.errors import DocumentStoreFailure, INTEGRITY_MISMATCH, UNKNOWN_VERSION
from tools.substrate.values import Version

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class FakeDocBank:
    name = "docbank"

    def __init__(self, seed="A"):
        self.seed, self.counter = seed, 0
        self.blobs, self.versions_by_id, self.superseded = {}, {}, {}
        self.calls = []

    def _ulid(self, kind):
        self.counter += 1
        digits = hashlib.sha256(f"{self.seed}{kind}{self.counter}".encode()).hexdigest()
        return "".join(ALPHABET[int(digits[i:i + 2], 16) % 32] for i in range(0, 26 * 2, 2))

    def put(self, content, *, expected_sha256, provenance=None):
        sha = hashlib.sha256(content).hexdigest()
        if sha != expected_sha256:
            raise DocumentStoreFailure("digest-mismatch")
        version = Version(self._ulid("v"), self._ulid("d"), sha, len(content))
        self.versions_by_id[version.version_id], self.blobs[version.version_id] = version, content
        return version

    def put_unchecked(self, content):
        """Retain ``content`` under its own hash, whatever any catalog pins (a bank knows no pins)."""
        return self.put(content, expected_sha256=hashlib.sha256(content).hexdigest())

    def tamper(self, version_id, content):
        """Replace the blob; the bank now reports the new blob's hash, as a bank that re-hashed would."""
        old = self.versions_by_id[version_id]
        self.blobs[version_id] = content
        self.versions_by_id[version_id] = Version(old.version_id, old.document_id,
                                                  hashlib.sha256(content).hexdigest(), len(content),
                                                  old.superseded_by)

    def get_version(self, version_id):
        if version_id not in self.versions_by_id:
            raise DocumentStoreFailure(UNKNOWN_VERSION)
        return self.versions_by_id[version_id]

    def versions(self, document_id):
        return [v for v in self.versions_by_id.values() if v.document_id == document_id]

    def read(self, version_id):
        version = self.get_version(version_id)
        if hashlib.sha256(self.blobs[version_id]).hexdigest() != version.sha256:
            raise DocumentStoreFailure(INTEGRITY_MISMATCH)
        return self.blobs[version_id]

    def mark_superseded(self, version_id, superseded_by):
        self.calls.append((version_id, superseded_by))
        old = self.get_version(version_id)
        self.get_version(superseded_by)
        self.versions_by_id[version_id] = Version(old.version_id, old.document_id, old.sha256, old.size,
                                                  superseded_by)
        return self.versions_by_id[version_id]

    def verify_integrity(self, version_id):
        try:
            self.read(version_id)
        except DocumentStoreFailure:
            return False
        return True

    def changes(self, cursor=None, *, limit=1000):
        raise NotImplementedError

    def audit_integrity(self, *, workers=4, limit=1000):
        raise NotImplementedError
