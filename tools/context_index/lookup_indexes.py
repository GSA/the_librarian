"""Lookup indexes of a published index, and the publication entry point that keeps them (Kata wpv2).

``sections.path``, ``sections.parent_id`` and ``aliases.section_id`` had no index, so removing a document
scanned whole tables, and with ``foreign_keys=ON`` SQLite also scanned them for the child rows of every
deleted section: an in-place publication of a few thousand sections took hours on a 7-million-section index.

Kept out of ``context_index.py`` on purpose: that file (and its DDL) is part of ``engine_fingerprint``, so
adding the indexes there would make every published index stale and force a full rebuild. Indexes change
no row and no metadata, so an index published without them simply gets them here, in place, and one that
already has them is left untouched.
"""
from contextlib import closing
import sqlite3

from tools.context_index import context_index as index

INDEXES = {
    "sections_path": "CREATE INDEX sections_path ON sections(path)",
    "sections_parent": "CREATE INDEX sections_parent ON sections(parent_id)",
    "aliases_section": "CREATE INDEX aliases_section ON aliases(section_id)",
}
WAIT = 20  # seconds to wait for readers that hold a snapshot before leaving the indexes for the next publication


def ensure(db):
    """Create the missing lookup indexes of the index at ``db``; return the names created.

    Best effort: a reader that keeps its snapshot past ``WAIT``, a full disk or a database that is not an
    index leaves the indexes for the next publication and never fails this one (it is only slower).
    The caller holds the publication lock."""
    if not db.is_file():
        return []
    created = []
    try:
        with closing(sqlite3.connect(db, timeout=WAIT, isolation_level=None)) as connection:
            # Only a Librarian index of the supported schema: any other database is left exactly as it is.
            if (connection.execute("PRAGMA application_id").fetchone()[0] != index.APPLICATION_ID
                    or connection.execute("PRAGMA user_version").fetchone()[0] != index.SCHEMA):
                return []
            have = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"sections", "aliases"} <= tables:
                return []
            for name, sql in INDEXES.items():
                if name not in have:
                    connection.execute(sql)
                    created.append(name)
    except sqlite3.Error:
        pass
    return created


def publish(root, manifest, db, config, manifest_hash, **options):
    """``context_index.build`` that first gives a published index its lookup indexes (so the removal is fast)
    and afterwards the index a clean build just wrote. ``publication["lookup_indexes_added"]`` names them."""
    added = ensure(db)
    result = index.build(root, manifest, db, config, manifest_hash, **options)
    added += [name for name in ensure(db) if name not in added]
    result["publication"]["lookup_indexes_added"] = added
    return result
