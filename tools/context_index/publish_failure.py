"""Why a publication failed, as a safe code, and whether a later pass may retry it (Kata wpv2).

Kept out of ``context_index.py``: that file is part of ``engine_fingerprint``. The index raises a plain
``IndexError_`` whose text may name a document path; the ledger stores only the code chosen here, never the text.
"""
from tools.context_index import proof_cache

# (message prefix, code, category). ``retryable``: the same pinned intent can run again. ``blocked``: the pinned
# inputs no longer match the world, so the stage stops; a later pass may stage a fresh revision (``TRANSIENT``).
REASONS = (
    ("Manifest changed during build", "publish-manifest-changed", "blocked"),
    ("Source, engine, or coverage inputs changed during build", "publish-inputs-changed", "blocked"),
    ("Another build holds", "publish-locked", "retryable"),
    ("Publication refused:", "publish-files-differ", "blocked"),
    ("Index document count differs", "publish-count-mismatch", "blocked"),
    ("Index integrity check failed", "publish-integrity", "blocked"),
    ("Index relationship validation failed", "publish-integrity", "blocked"),
    ("Index missing", "publish-index-unusable", "blocked"),
    ("Superseded FCTX index identity", "publish-index-unusable", "blocked"),
    ("Refusing non-index database", "publish-index-unusable", "blocked"),
    ("Unsupported index database schema", "publish-index-unusable", "blocked"),
)
DEFAULT = ("publish-input-invalid", "blocked")  # a selected file or the selection itself failed a check
# Codes of a publication that failed because the world moved or a lock was busy, not because an input is wrong.
# ``native-input`` is what such failures were recorded as before these codes existed.
TRANSIENT = frozenset({"publish-manifest-changed", "publish-inputs-changed", "publish-locked", "toolkit-changed",
                       "changed-publication-inputs", "stale-publication", "native-input"})
# Publication revisions one request chain may stage (the first included): one more per pass, so a fault that
# never clears stops after this many and stays visible.
MAX_REVISIONS = 5


def classify(error):
    """``(category, code)`` for an ``IndexError_`` of a publication; the message is never kept."""
    text = str(error)
    for prefix, code, category in REASONS:
        if text.startswith(prefix):
            return category, code
    return DEFAULT[1], DEFAULT[0]


def toolkit_stamp():
    """Digest of every toolkit source and schema file: changes when the checkout is updated (``git pull``)."""
    return proof_cache._code()
