"""One failure type for every port, so callers do not depend on a backend's own exception classes."""

OUTPUT_EXISTS = "output-exists"
OUTPUT_INSIDE_INSTANCE = "output-inside-instance"
UNSUPPORTED_FORMAT = "unsupported-format"
VERSION_MISMATCH = "version-mismatch"
EXTRACTION_REFUSED = "extraction-refused"
ROOT_REQUIRED = "root-required"

DIGEST_MISMATCH = "digest-mismatch"
INTEGRITY_MISMATCH = "integrity-mismatch"
SUPERSESSION_REFUSED = "supersession-refused"
UNKNOWN_VERSION = "unknown-version"
UNKNOWN_DOCUMENT = "unknown-document"
CURSOR_EXPIRED = "cursor-expired"
INVALID_PROVENANCE = "invalid-provenance"
BINDING_REFUSED = "binding-refused"
UNKNOWN_BINDING = "unknown-binding"
AMBIGUOUS_BINDING = "ambiguous-binding"
RECEIPT_CONFLICT = "receipt-conflict"
AMBIGUOUS_CHAIN = "ambiguous-chain"
INTAKE_NOT_API_ONLY = "intake-not-api-only"
DAEMON_UPGRADE_REQUIRED = "daemon-upgrade-required"
BACKEND_CONFIG = "backend-config"
BACKEND_UNAVAILABLE = "backend-unavailable"
BACKEND_REFUSED = "backend-refused"
STALE_REVISION = "stale-revision"
UNSUPPORTED_OPERATION = "unsupported-operation"


class SubstrateFailure(Exception):
    """A refusal by a backend. ``code`` is a short body-free string; the message never holds source text."""

    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or code)

    def __reduce__(self):  # keep the code when a failure crosses a worker process
        return type(self), (self.code, str(self))


class BackupFailure(SubstrateFailure):
    """A ``Backup`` backend refused or could not complete an operation."""


class ExtractionFailure(SubstrateFailure):
    """An ``Extractor`` backend refused or could not read the content; ``code`` is the engine's own stable
    refusal code (for example ``needs-converter-runtime`` or ``extract-timeout``) or one of the codes above."""


class DocumentStoreFailure(SubstrateFailure):
    """A ``DocumentStore`` backend refused an operation. A refusal that came from intake keeps the
    intake code (for example ``submission_conflict`` or ``unsupported_type``)."""


REFUSED = "refused"
UNKNOWN_FILTER = "unknown-filter"
NO_CONFIG = "no-config"
NO_SNAPSHOT = "no-snapshot"
SNAPSHOT_REFUSED = "snapshot-refused"
FENCE_CAPACITY = "fence-capacity"
VAULT_MISMATCH = "vault-mismatch"
FENCE_LEAK = "fence-leak"
NOT_LEXICAL = "not-lexical"
COVERAGE_INCOMPLETE = "coverage-incomplete"
OUTLINE_CAPACITY = "outline-capacity"


class RetrieverFailure(SubstrateFailure):
    """A ``Retriever`` backend refused a request. A refusal that the local index raised keeps it as
    ``__cause__`` and its message, so callers print the same text as before."""
