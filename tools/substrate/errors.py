"""One failure type for every port, so callers do not depend on a backend's own exception classes."""

OUTPUT_EXISTS = "output-exists"
OUTPUT_INSIDE_INSTANCE = "output-inside-instance"


class SubstrateFailure(Exception):
    """A refusal by a backend. ``code`` is a short body-free string; the message never holds source text."""

    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or code)


class BackupFailure(SubstrateFailure):
    """A ``Backup`` backend refused or could not complete an operation."""


REFUSED = "refused"
UNKNOWN_FILTER = "unknown-filter"
NO_CONFIG = "no-config"


class RetrieverFailure(SubstrateFailure):
    """A ``Retriever`` backend refused a request. A refusal that the local index raised keeps it as
    ``__cause__`` and its message, so callers print the same text as before."""
