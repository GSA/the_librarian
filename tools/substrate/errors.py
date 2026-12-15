"""One failure type for every port, so callers do not depend on a backend's own exception classes."""

OUTPUT_EXISTS = "output-exists"
OUTPUT_INSIDE_INSTANCE = "output-inside-instance"
UNSUPPORTED_FORMAT = "unsupported-format"
VERSION_MISMATCH = "version-mismatch"
EXTRACTION_REFUSED = "extraction-refused"
ROOT_REQUIRED = "root-required"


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
