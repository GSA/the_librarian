-- Generated from tools/context_index/silver.py (DDL); do not edit.
-- Schema version 1; structure only, not a data backup or restore procedure.
PRAGMA application_id=1280527446;
PRAGMA user_version=1;

CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE work_items (
    id TEXT PRIMARY KEY, system TEXT NOT NULL, instance TEXT NOT NULL, type TEXT NOT NULL, ref TEXT NOT NULL, title TEXT NOT NULL,
    status TEXT NOT NULL, updated TEXT NOT NULL, ci_refs TEXT NOT NULL, collector_receipt TEXT,
    observed_at TEXT, upstream_effective_at TEXT, scan_completeness TEXT, receipt_id TEXT NOT NULL, path TEXT NOT NULL, locator TEXT NOT NULL, source_hash TEXT NOT NULL, confidence TEXT NOT NULL, correction_status TEXT NOT NULL CHECK (correction_status IN ('none','open','resolved')));
CREATE TABLE cmdb_items (
    id TEXT PRIMARY KEY, instance TEXT NOT NULL, sys_id TEXT NOT NULL, name TEXT NOT NULL, sys_class_name TEXT NOT NULL,
    operational_status TEXT NOT NULL, collector_receipt TEXT, observed_at TEXT, upstream_effective_at TEXT,
    scan_completeness TEXT, receipt_id TEXT NOT NULL, path TEXT NOT NULL, locator TEXT NOT NULL, source_hash TEXT NOT NULL, confidence TEXT NOT NULL, correction_status TEXT NOT NULL CHECK (correction_status IN ('none','open','resolved')));
CREATE TABLE cmdb_relationships (
    id TEXT PRIMARY KEY, instance TEXT NOT NULL, sys_id TEXT NOT NULL, type TEXT NOT NULL, parent_sys_id TEXT NOT NULL,
    child_sys_id TEXT NOT NULL, parent_item_id TEXT REFERENCES cmdb_items(id),
    child_item_id TEXT REFERENCES cmdb_items(id), collector_receipt TEXT, observed_at TEXT,
    upstream_effective_at TEXT, scan_completeness TEXT, receipt_id TEXT NOT NULL, path TEXT NOT NULL, locator TEXT NOT NULL, source_hash TEXT NOT NULL, confidence TEXT NOT NULL, correction_status TEXT NOT NULL CHECK (correction_status IN ('none','open','resolved')));
CREATE TABLE business_processes (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('process','workflow','capability')),
    receipt_id TEXT NOT NULL, path TEXT NOT NULL, locator TEXT NOT NULL, source_hash TEXT NOT NULL, confidence TEXT NOT NULL, correction_status TEXT NOT NULL CHECK (correction_status IN ('none','open','resolved')));
CREATE TABLE domain_entities (
    id TEXT PRIMARY KEY, name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('actor','role','external_feed','system','rule')), receipt_id TEXT NOT NULL, path TEXT NOT NULL, locator TEXT NOT NULL, source_hash TEXT NOT NULL, confidence TEXT NOT NULL, correction_status TEXT NOT NULL CHECK (correction_status IN ('none','open','resolved')));
CREATE TABLE ontology_edges (
    id TEXT PRIMARY KEY, edge_type TEXT NOT NULL CHECK (edge_type IN
        ('governed_by','participates_in','depends_on','references_ci','supersedes')),
    from_id TEXT NOT NULL, to_id TEXT NOT NULL, receipt_id TEXT NOT NULL, path TEXT NOT NULL, locator TEXT NOT NULL, source_hash TEXT NOT NULL, confidence TEXT NOT NULL, correction_status TEXT NOT NULL CHECK (correction_status IN ('none','open','resolved')));
CREATE TABLE evidence (
    owner_id TEXT NOT NULL, locator TEXT NOT NULL, receipt_id TEXT NOT NULL, path TEXT NOT NULL,
    source_hash TEXT NOT NULL, confidence TEXT NOT NULL, correction_status TEXT NOT NULL,
    attribution TEXT, whole INTEGER NOT NULL DEFAULT 0, open_corrections TEXT NOT NULL DEFAULT '[]',
    learnings TEXT NOT NULL DEFAULT '[]', attributions TEXT NOT NULL DEFAULT '[]', PRIMARY KEY (owner_id, locator));
CREATE TABLE projected_documents (
    path TEXT PRIMARY KEY, receipt_id TEXT NOT NULL, source_hash TEXT NOT NULL);
CREATE INDEX ontology_edges_from ON ontology_edges(from_id);
CREATE INDEX ontology_edges_to ON ontology_edges(to_id);

CREATE TABLE work_item_revisions (
    id TEXT PRIMARY KEY, work_item_id TEXT NOT NULL REFERENCES work_items(id), receipt_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('current','superseded')), superseded_by_receipt TEXT,
    published_at TEXT, locator TEXT NOT NULL, UNIQUE (work_item_id, receipt_id));
