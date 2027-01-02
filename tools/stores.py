"""The authority stores, described once: backup, audit, initialization and schema export read this table.

A new authority store is one row here (plus its own module); no other file lists the stores.
Importing this module imports no store, so schema export and argument parsing stay light.
"""
from dataclasses import dataclass
import importlib


@dataclass(frozen=True)
class Store:
    name: str                   # the CLI/archive name: ``tools.backups --store`` and the instance-backup entry
    module: str                 # exports ``locations``, ``status``, ``backup``, ``backup_inventory``, ``prune``
    schema_module: str          # defines ``APPLICATION_ID`` and the schema; export_schemas reads its source text
    schema_file: str            # the tracked snapshot under ``tools/schemas``
    count: str                  # the ``status`` key holding the record count (``records``, ``events``, ``entries``)
    optional: bool = False      # an instance that never initialized it has none: skip it when absent
    init_by_default: bool = False   # ``tools.initialize`` creates it; lazy stores appear on first use
    audited: bool = False       # ``status`` replays only with ``audit=True`` (it otherwise trusts a receipt)
    verifier: str = "verified_snapshot"   # name of the module function that verifies one snapshot file
    verify_root: bool = False   # that function also takes the instance root
    ddl: str = "DDL"            # the schema text and version constants in ``schema_module``
    version: str = "SCHEMA"

    def load(self):
        return importlib.import_module(self.module)

    def application_id(self):
        return importlib.import_module(self.schema_module).APPLICATION_ID

    def verify(self, root):
        """One snapshot file -> its verified state."""
        verify = getattr(self.load(), self.verifier)
        return (lambda path: verify(path, root)) if self.verify_root else verify

    def source(self):
        """The schema source path relative to the repository root, without importing it."""
        return self.schema_module.replace(".", "/") + ".py"

    def exists(self, root):
        return self.load().locations(root)[1].exists()


_REVIEW = "tools.review_events."
AUTHORITY = (
    Store("catalog", "tools.catalog.catalog_store", "tools.catalog.storage", "catalog.sql", "records",
          init_by_default=True, audited=True, verifier="verify_backup", ddl="SQL", version="VERSION"),
    Store("review-events", _REVIEW + "event_store", _REVIEW + "event_history", "review-events.sql", "events",
          init_by_default=True, audited=True, verify_root=True, ddl="SQL", version="VERSION"),
    Store("claim-corrections", _REVIEW + "corrections", _REVIEW + "corrections", "corrections.sql", "records",
          optional=True),
    Store("agent-learnings", _REVIEW + "learnings", _REVIEW + "learnings", "learnings.sql", "entries",
          optional=True, init_by_default=True),
    Store("document-validity", _REVIEW + "validity", _REVIEW + "validity", "validity.sql", "records",
          optional=True),
    Store("answer-cards", _REVIEW + "cards", _REVIEW + "cards", "cards.sql", "entries",
          optional=True, init_by_default=True),
    Store("agent-contradictions", _REVIEW + "contradictions", _REVIEW + "contradictions", "contradictions.sql",
          "entries", optional=True, init_by_default=True),
    Store("open-questions", _REVIEW + "questions", _REVIEW + "questions", "questions.sql", "entries",
          optional=True, init_by_default=True),
)
NAMES = tuple(store.name for store in AUTHORITY)
