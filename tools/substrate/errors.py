"""One failure type for every port, so callers do not depend on a backend's own exception classes."""

OUTPUT_EXISTS = "output-exists"
OUTPUT_INSIDE_INSTANCE = "output-inside-instance"

DIGEST_MISMATCH = "digest-mismatch"
INTEGRITY_MISMATCH = "integrity-mismatch"
SUPERSESSION_REFUSED = "supersession-refused"
UNKNOWN_VERSION = "unknown-version"
UNKNOWN_DOCUMENT = "unknown-document"
CURSOR_EXPIRED = "cursor-expired"
INVALID_PROVENANCE = "invalid-provenance"


class SubstrateFailure(Exception):
    """A refusal by a backend. ``code`` is a short body-free string; the message never holds source text."""

    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or code)


class BackupFailure(SubstrateFailure):
    """A ``Backup`` backend refused or could not complete an operation."""


class DocumentStoreFailure(SubstrateFailure):
    """A ``DocumentStore`` backend refused an operation. A refusal that came from intake keeps the
    intake code (for example ``submission_conflict`` or ``unsupported_type``)."""


REFUSED = "refused"
UNKNOWN_FILTER = "unknown-filter"
NO_CONFIG = "no-config"


class RetrieverFailure(SubstrateFailure):
    """A ``Retriever`` backend refused a request. A refusal that the local index raised keeps it as
    ``__cause__`` and its message, so callers print the same text as before."""
