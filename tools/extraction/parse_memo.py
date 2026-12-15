"""A small per-process memo of the newest finished parses, shared by the native extractor and the converter.

Stages of one document (prepare, its guards, register) run back to back, so one entry is enough and memory
stays at one payload. The key is the observed content hash and the extractor identity, so a changed source or
extractor is a different key and is parsed afresh; only a finished parse is kept. Callers treat the payload as
read-only. The memo is never persisted or trusted for a source read.
"""
from collections import OrderedDict
from contextlib import contextmanager

KEEP_BYTES = 32 * 1024 * 1024


class ParseMemo:
    def __init__(self):
        self._entries = OrderedDict()  # key -> (payload, size)
        self._keep = 1

    def clear(self):
        self._entries.clear()

    def _trim(self):
        while len(self._entries) > self._keep or (
                len(self._entries) > 1 and sum(size for _, size in self._entries.values()) > KEEP_BYTES):
            self._entries.popitem(last=False)

    def __contains__(self, key):
        return key in self._entries

    def get(self, key):
        """The remembered payload for ``key``, or None."""
        if key not in self._entries:
            return None
        self._entries.move_to_end(key)
        return self._entries[key][0]

    def put(self, key, payload, size):
        self._entries[key] = (payload, size)
        self._entries.move_to_end(key)
        self._trim()

    @contextmanager
    def keeping(self, count):
        """Remember up to ``count`` parses (and at most ``KEEP_BYTES`` of source bytes) while a batch runs.

        A batch prepares every document and then re-reads each one in its guard; one remembered parse
        would be evicted by the next document.
        """
        previous = self._keep
        self._keep = max(previous, count)
        try:
            yield
        finally:
            self._keep = previous
            self._trim()
