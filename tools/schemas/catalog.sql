-- Generated from tools/catalog/storage.py (SQL); do not edit.
-- Schema version 1; structure only, not a data backup or restore procedure.
PRAGMA application_id=1279476052;
PRAGMA user_version=1;

CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE revisions(
 revision INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, actor TEXT NOT NULL,
 reason TEXT NOT NULL, committed_at TEXT NOT NULL, input_hash TEXT NOT NULL,
 record_count INTEGER NOT NULL CHECK(record_count>0), previous_hash TEXT NOT NULL,
 revision_hash TEXT NOT NULL);
CREATE TABLE versions(
 revision INTEGER NOT NULL REFERENCES revisions(revision), ordinal INTEGER NOT NULL,
 record_id TEXT NOT NULL, payload TEXT NOT NULL, payload_hash TEXT NOT NULL,
 PRIMARY KEY(revision,ordinal), UNIQUE(revision,record_id));
CREATE TABLE current_records(
 record_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
 ordinal INTEGER NOT NULL,
 FOREIGN KEY(revision,ordinal) REFERENCES versions(revision,ordinal));
CREATE INDEX versions_record ON versions(record_id,revision);

CREATE TRIGGER immutable_metadata_update BEFORE UPDATE ON metadata BEGIN SELECT RAISE(ABORT,'immutable catalog history'); END;
CREATE TRIGGER immutable_metadata_delete BEFORE DELETE ON metadata BEGIN SELECT RAISE(ABORT,'immutable catalog history'); END;
CREATE TRIGGER immutable_revisions_update BEFORE UPDATE ON revisions BEGIN SELECT RAISE(ABORT,'immutable catalog history'); END;
CREATE TRIGGER immutable_revisions_delete BEFORE DELETE ON revisions BEGIN SELECT RAISE(ABORT,'immutable catalog history'); END;
CREATE TRIGGER immutable_versions_update BEFORE UPDATE ON versions BEGIN SELECT RAISE(ABORT,'immutable catalog history'); END;
CREATE TRIGGER immutable_versions_delete BEFORE DELETE ON versions BEGIN SELECT RAISE(ABORT,'immutable catalog history'); END;
CREATE INDEX versions_lookup_path ON versions(json_extract(payload,'$.data.path')) WHERE json_extract(payload,'$.data.path') IS NOT NULL;
CREATE INDEX versions_lookup_receipt_id ON versions(json_extract(payload,'$.data.receipt_id')) WHERE json_extract(payload,'$.data.receipt_id') IS NOT NULL;
CREATE INDEX versions_lookup_parent_id ON versions(json_extract(payload,'$.data.parent_id')) WHERE json_extract(payload,'$.data.parent_id') IS NOT NULL;
CREATE INDEX versions_lookup_artifact_id ON versions(json_extract(payload,'$.data.artifact_id')) WHERE json_extract(payload,'$.data.artifact_id') IS NOT NULL;
CREATE INDEX versions_lookup_from_id ON versions(json_extract(payload,'$.data.from_id')) WHERE json_extract(payload,'$.data.from_id') IS NOT NULL;
CREATE INDEX versions_lookup_to_id ON versions(json_extract(payload,'$.data.to_id')) WHERE json_extract(payload,'$.data.to_id') IS NOT NULL;
CREATE TABLE refs(ref TEXT NOT NULL, revision INTEGER NOT NULL, ordinal INTEGER NOT NULL, PRIMARY KEY(ref,revision,ordinal)) WITHOUT ROWID;
CREATE TRIGGER versions_lookup_refs AFTER INSERT ON versions WHEN json_extract(NEW.payload,'$.kind')='receipt' BEGIN INSERT OR IGNORE INTO refs SELECT j.value,NEW.revision,NEW.ordinal FROM json_each(NEW.payload,'$.data.source_ids') j; END;
CREATE TABLE substrate_identity_map(
 receipt_id TEXT NOT NULL, artifact_id TEXT NOT NULL, source_id TEXT NOT NULL, rendition_path TEXT,
 source_sha256 TEXT NOT NULL CHECK(length(source_sha256)=64 AND source_sha256 NOT GLOB '*[^0-9a-f]*'),
 rendition_sha256 TEXT CHECK(rendition_sha256 IS NULL OR (length(rendition_sha256)=64 AND rendition_sha256 NOT GLOB '*[^0-9a-f]*')),
 collector_receipt_id TEXT, origin_key TEXT NOT NULL,
 backend_kind TEXT NOT NULL CHECK(backend_kind IN ('local','docbank')),
 backend_document_id TEXT NOT NULL, backend_version_id TEXT NOT NULL,
 backend_blob_sha256 TEXT NOT NULL CHECK(length(backend_blob_sha256)=64 AND backend_blob_sha256 NOT GLOB '*[^0-9a-f]*'),
 bound_at_revision INTEGER NOT NULL REFERENCES revisions(revision), bound_at TEXT NOT NULL,
 CHECK((rendition_path IS NULL)=(rendition_sha256 IS NULL)),
 CHECK(backend_blob_sha256=COALESCE(rendition_sha256,source_sha256)));
CREATE UNIQUE INDEX substrate_identity_backend_version ON substrate_identity_map(backend_kind,backend_version_id);
CREATE UNIQUE INDEX substrate_identity_receipt_artifact ON substrate_identity_map(receipt_id,backend_kind,artifact_id);
CREATE UNIQUE INDEX substrate_identity_rendition ON substrate_identity_map(rendition_path,backend_kind) WHERE rendition_path IS NOT NULL;
CREATE INDEX substrate_identity_join ON substrate_identity_map(source_sha256,origin_key);
CREATE INDEX substrate_identity_collector ON substrate_identity_map(collector_receipt_id) WHERE collector_receipt_id IS NOT NULL;
CREATE TRIGGER substrate_identity_fixed BEFORE UPDATE ON substrate_identity_map WHEN OLD.receipt_id IS NOT NEW.receipt_id OR OLD.artifact_id IS NOT NEW.artifact_id OR OLD.source_id IS NOT NEW.source_id OR OLD.rendition_path IS NOT NEW.rendition_path OR OLD.collector_receipt_id IS NOT NEW.collector_receipt_id OR OLD.origin_key IS NOT NEW.origin_key OR OLD.backend_kind IS NOT NEW.backend_kind OR ((OLD.source_sha256 IS NOT NEW.source_sha256 OR OLD.rendition_sha256 IS NOT NEW.rendition_sha256 OR OLD.backend_blob_sha256 IS NOT NEW.backend_blob_sha256) AND (NEW.backend_blob_sha256 IS NOT (SELECT json_extract(v.payload,'$.data.sha256') FROM current_records c JOIN versions v ON v.revision=c.revision AND v.ordinal=c.ordinal WHERE c.record_id=NEW.artifact_id) OR NEW.source_sha256 IS NOT CASE WHEN NEW.rendition_path IS NULL THEN NEW.backend_blob_sha256 ELSE (SELECT json_extract(v.payload,'$.data.sha256') FROM current_records c JOIN versions v ON v.revision=c.revision AND v.ordinal=c.ordinal WHERE c.record_id=(SELECT json_extract(v.payload,'$.data.parent_id') FROM current_records c JOIN versions v ON v.revision=c.revision AND v.ordinal=c.ordinal WHERE c.record_id=NEW.artifact_id)) END)) BEGIN SELECT RAISE(ABORT,'identity map keys are immutable'); END;
CREATE TRIGGER substrate_identity_kept BEFORE DELETE ON substrate_identity_map BEGIN SELECT RAISE(ABORT,'identity map bindings are never deleted'); END;
