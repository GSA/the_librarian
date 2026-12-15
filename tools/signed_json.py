"""Private, checksummed JSON records beside a store (shared by the index flags and the freshness memo).

A record is trusted only when it is a private regular file this user wrote (no symlink, no group or
other access, within ``limit``), declares the expected ``format`` and carries the checksum of its own
other fields. Anything else reads as absent: these files are caches and reports, not access controls.
"""
import hashlib
import json
import os
import stat
import uuid


def checksum(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def read(path, format_, limit):
    """The record at ``path`` without its checksum, or None when absent or untrusted."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        # Only a private regular file this user wrote is ever trusted.
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid()
                or info.st_size > limit):
            return None
        raw = stream.read(limit + 1)
    record = json.loads(raw.decode("utf-8"))
    if not isinstance(record, dict) or record.get("format") != format_:
        return None
    signed = {key: value for key, value in record.items() if key != "checksum"}
    return signed if record.get("checksum") == checksum(signed) else None


def write(path, record):
    """Replace ``path`` with ``record`` and its checksum, privately and atomically."""
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.partial")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump({**record, "checksum": checksum(record)}, stream, sort_keys=True, separators=(",", ":"))
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)
