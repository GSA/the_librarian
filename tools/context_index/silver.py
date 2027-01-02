"""Freshness-bound Silver projection: work items, CMDB and an evidence-backed process/domain ontology (Kata fqr3).

A derived, rebuildable SQLite file (``silver.sqlite3`` beside the context index, application ID ``LSLV``) built
from what the index already publishes: the selected, qualified renditions (``LCTX`` over ``LCAT`` and ``LREV``),
the claim-correction store and the agent-learning store. It is never an authority and holds nothing a
rebuild cannot recompute.

* **Selection boundary.** Only documents in the index's ``rendition_documents`` (the published selection)
  are read; an unselected receipt, a superseded revision or a withheld document contributes nothing.
* **Freshness.** The file records the index's own metadata (manifest, rendition identity, policy, audience, engine),
  the correction and learning state tokens and this module's fingerprint. A read refuses when the index is stale
  (the same check ``LCTX`` reads make) or any pinned value differs, and when the projection is missing.
* **Atomic publication.** Built in a private temporary file under the publication lock, integrity-checked, fsynced
  and renamed over the previous file only if the index and overlays did not change during the build.
* **Deterministic.** No clock, random or build-order input reaches a row: the same authority state gives the same rows.
* **Evidence.** Every node and edge has at least one ``evidence`` row, a ``path#line-N`` locator that exists in the
  index, with the document's source hash, receipt, ``confidence-v1`` label and open-correction status.
  Rows are extracted by rules (``silver_records``), never by a model: a record's own JSON fields, or a labelled
  statement line (``Process:``, ``Actor:``, ``Governed by:`` ...).
"""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import uuid
from contextlib import closing, contextmanager

from tools import policy
from tools.context_index import (
    confidence, contradictions, corrections, questions as open_questions, silver_queries, silver_records as records,
    snapshot as published,
)
from tools.context_index.context_index import (
    IndexError_, digest, fail, load_catalog, load_manifest, no_symlinks, open_index, publication_lock,
    read_overlay, readonly, receipt_number,
)

SCHEMA = 1
APPLICATION_ID = 0x4C534C56  # "LSLV"
NOTICE = ("Derived Silver projection of qualified documents and structured records: discovery only, never an "
          "authority. Cite the evidence locators (read them with get) and prefer rows with normal confidence; "
          "an open correction or low confidence marks shaky text, it is not withheld.")
LINE_FORMATS = frozenset({"text", "converted", "mhtml", "pdf-text", "ocr", "pdf-pages"})
EDGES = ("governed_by", "participates_in", "depends_on", "references_ci", "supersedes")
KINDS = ("work_items", "work_item_revisions", "cmdb_items", "cmdb_relationships", "business_processes",
         "domain_entities", "ontology_edges", "evidence")
DDL = """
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
"""


def location(db):
    """The projection file beside index database ``db``: ``<name>.silver.sqlite3`` (ignored like the index)."""
    db = Path(db)
    return db.with_name(db.stem + ".silver.sqlite3")


def engine_fingerprint():
    return digest(b"\0".join(Path(path).read_bytes() for path in (__file__, records.__file__)))


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------------------- authority pins

def overlays(root):
    """``(corrections snapshot, learnings snapshot)``; each None without its store, an invalid one refuses."""
    return (read_overlay("corrections", "Claim-correction", root),
            read_overlay("learnings", "Agent-learning", root))


ACCEPTED = "accepted-learnings"
# Metadata of the projection that makes the *whole* file unreadable when it differs: the file format, the code
# that wrote it and the audience, policy and corpus it was built for. Everything else (a new manifest entry, a
# newly indexed receipt, a correction, a learning) is reported as pending or checked per row (``Checker``).
REFUSING = ("schema_version", "engine_fingerprint", "index.audience", "index.policy_hash", "index.corpus_root")  # see live_boundary


def accepted_learning_ids(snapshot):
    """The IDs of accepted learnings; an unreviewed, rejected, superseded or retracted one is not Silver input."""
    if snapshot is None:
        return []
    return sorted(record["learning_id"] for record in snapshot.learnings
                  if snapshot.disposition(record["learning_id"]) == "accepted")


def expected_metadata(lctx_metadata, correction_snapshot, learning_snapshot):
    """The values a fresh projection records: every index metadata key, the correction token, a digest of the
    accepted learnings (an unreviewed learning does not change it) and this engine."""
    return {"schema_version": str(SCHEMA), "engine_fingerprint": engine_fingerprint(),
            "corrections_state": "absent" if correction_snapshot is None else correction_snapshot.state["state_token"],
            ACCEPTED: digest(canonical(accepted_learning_ids(learning_snapshot)).encode("utf-8")),
            **{"index." + key: value for key, value in sorted(lctx_metadata.items())}}


def index_metadata(connection):
    return dict(connection.execute("SELECT key,value FROM metadata"))


# ---------------------------------------------------------------------------------------- reading the index

class Reader:
    """The selected rendition documents of one fresh index, with confidence and correction placement."""

    def __init__(self, root, connection, correction_snapshot, learning_snapshot=None):
        self.root, self.connection = root, connection
        self.cited = {}
        for record in (learning_snapshot.learnings if learning_snapshot is not None else ()):
            if learning_snapshot.disposition(record["learning_id"]) == "accepted":
                for citation in record["citations"]:
                    if citation["type"] == "corpus":
                        self.cited.setdefault(citation["locator"], set()).add(record["learning_id"])
        placements = corrections.place(connection, correction_snapshot)
        self.by_section = corrections.sections(connection, placements)
        self.by_path = {}
        for section_id, found in self.by_section.items():
            path = connection.execute("SELECT path FROM sections WHERE id=?", (section_id,)).fetchone()[0]
            self.by_path.setdefault(path, {}).update({p["entry"]["correction_id"]: p for p in found})
        self.labels = {path: json.loads(label) for path, label in connection.execute(
            "SELECT path,label FROM document_confidence")}
        self.known = {}
        for path, source_hash, payload in connection.execute(
                "SELECT d.path,d.hash,r.payload FROM documents d JOIN rendition_documents r ON r.path=d.path "
                "ORDER BY d.path"):
            value = json.loads(payload)
            self.known[path] = (source_hash, value["source"]["receipt_id"], value["format"])

    def documents(self):
        """``[(path, source_hash, receipt_id, lines)]`` of the selected text renditions, in path order.

        ``lines`` is read from the retained extraction and checked against the hash the index recorded."""
        found = []
        for path, (source_hash, receipt_id, format_) in sorted(self.known.items()):
            if format_ not in LINE_FORMATS:
                continue
            raw = no_symlinks(self.root / path).read_bytes()
            if digest(raw) != source_hash:
                fail(f"Selected rendition changed since the index was built: {path}")
            lines = [(item["line"], item["text"]) for item in json.loads(raw.decode("utf-8"))["payload"]["lines"]]
            found.append((path, source_hash, receipt_id, lines))
        return found

    def evidence(self, path, number, *, whole=False, extra=None):
        """The evidence of line ``number`` of ``path``, or None when the index has no such locator.

        ``whole`` marks a structured record by any correction placed in its document, not only on that line."""
        locator = f"{path}#line-{number}"
        section = self.connection.execute(
            "SELECT s.id FROM aliases a JOIN sections s ON s.id=a.section_id WHERE a.locator=?",
            (locator,)).fetchone()
        if section is None or path not in self.known:
            return None
        placed = (self.by_path.get(path, {}) if whole else
                  {p["entry"]["correction_id"]: p for p in self.by_section.get(section["id"], [])})
        label = self.labels[path]
        opened = [p for p in placed.values() if p["open"]]
        if opened:
            label = confidence.with_reason(label, "open-correction", [corrections._detail(p) for p in opened])
        if extra is not None:
            label = confidence.with_reason(label, *extra)
        source_hash, receipt_id, _ = self.known[path]
        return {"locator": locator, "path": path, "source_hash": source_hash, "receipt_id": receipt_id,
                "confidence": label, "correction_status": "open" if opened else "resolved" if placed else "none",
                "whole": whole, "open_corrections": sorted(p["entry"]["correction_id"] for p in opened),
                "learnings": sorted(self.cited.get(locator, set()) | self.cited.get(path, set()))}


def anchor_line(lines, anchor):
    """The first line holding ``anchor`` (a record's identifying key), else the first line."""
    return next((number for number, text in lines if anchor in text), lines[0][0])


def merged(evidence):
    """A node's label: normal when any of its evidence is normal, else every reason of its evidence. An open
    correction on any evidence is never hidden by other evidence: its ``open-correction`` reason always stays."""
    labels = [item["confidence"] for item in evidence]
    reasons = [] if any(label["level"] == "normal" for label in labels) else [
        reason for label in labels for reason in label["reasons"]]
    reasons.extend(reason for item in evidence if item["correction_status"] == "open"
                   for reason in item["confidence"]["reasons"] if reason["code"] == "open-correction")
    return confidence.label(reasons)


def correction_of(evidence):
    states = {item["correction_status"] for item in evidence}
    return "open" if "open" in states else "resolved" if "resolved" in states else "none"


# ---------------------------------------------------------------------------------------- building

NODES = ("work_items", "cmdb_items", "cmdb_relationships", "business_processes", "domain_entities")


class Graph:
    """Nodes, edges and their evidence in memory; written in a fixed order, so a rebuild is identical."""

    def __init__(self):
        self.rows = {name: {} for name in (*NODES, "ontology_edges")}
        self.evidence = {}
        self.revisions = {}
        self.pending = []
        self.documents = []
        self.unresolved = 0

    def add(self, table, node_id, row, evidence):
        self.rows[table].setdefault(node_id, row)
        for item in (evidence, *evidence.get("also", ())):
            self.cite(node_id, item)
        return node_id

    def cite(self, owner, item):
        """Record ``item`` as evidence of ``owner``. Learnings that assert the same fact at one locator share one
        evidence row listing every attribution, so revoking one leaves the others' support; text the document
        itself states at that locator is never replaced by, or counted as, a learning's claim."""
        held = self.evidence.setdefault(owner, {})
        current = held.get(item["locator"])
        asserted = [item["attribution"]] if item.get("attribution") else []
        if current is None or (current["attributions"] and not asserted):
            held[item["locator"]] = {**item, "attributions": asserted}
        elif current["attributions"] and asserted[0] not in current["attributions"]:
            current["attributions"].append(asserted[0])

    def replace(self, table, node_id, row, evidence):
        """Records arrive oldest revision first, so the newest revision of a record replaces the older ones."""
        self.rows[table].pop(node_id, None)
        self.evidence.pop(node_id, None)
        return self.add(table, node_id, row, evidence)

    def edge(self, edge_type, source, target, evidence):
        if evidence is not None:
            edge_id = records.identifier("edge", edge_type, source, target)
            self.add("ontology_edges", edge_id, {"edge_type": edge_type, "from_id": source, "to_id": target},
                     evidence)


def collectors(root, receipts):
    """``{receipt_id: origin.collector}`` read from the verified submission sidecars of ``receipts``."""
    if not receipts:
        return {}
    from tools.context_index.context_index import rendition_api
    catalog = load_catalog()
    engine = rendition_api(root)
    snapshot, found = catalog.receipt_snapshot(root, sorted(receipts), limit=100)
    result = {}
    for receipt_id in sorted(receipts):
        origin = confidence.declared_origin(
            root, found[receipt_id]["records"], snapshot["registrations"][receipt_id]["artifact"],
            lambda path: catalog.private_file(no_symlinks(path)), engine)
        result[receipt_id] = (origin or {}).get("collector") or {}
    return result


def gather(root, connection, correction_snapshot, learning_snapshot):
    """The ``Graph`` of the index behind ``connection`` and the counts of structured and prose documents."""
    reader = Reader(root, connection, correction_snapshot, learning_snapshot)
    graph, structured, prose = Graph(), [], []
    for entry in sorted(reader.documents(), key=lambda e: (receipt_number(e[0]), e[0])):
        found = records.structured("".join(text for _, text in entry[3])) if reader.known[entry[0]][2] == "text" else None
        (structured if found else prose).append((entry, found))
    declared = collectors(root, {entry[2] for entry, _ in structured})
    for (path, source_hash, receipt_id, lines), (kind, fields) in structured:
        number = anchor_line(lines, fields["anchor"])
        evidence = reader.evidence(path, number, whole=True)
        if evidence is None:
            continue
        collector = declared.get(receipt_id, {})
        origin = {name: collector.get(name) for name in ("observed_at", "upstream_effective_at", "scan_completeness")}
        origin["collector_receipt"] = collector.get("receipt_id")
        if kind == "work_item":
            key = records.identifier("wi", fields["system"], fields["instance"], fields["ref"])
            row = {name: fields[name] for name in ("system", "instance", "type", "ref", "title", "status", "updated")}
            row["ci_refs"] = "; ".join(fields["ci_refs"])
            history = graph.revisions.setdefault(key, {})
            for older in history.values():
                older["state"], older["superseded_by"] = "superseded", receipt_id
            history[receipt_id] = {"state": "current", "superseded_by": None, "published_at": None,
                                   "locator": evidence["locator"]}
            graph.replace("work_items", key, {**row, **origin}, evidence)
        elif kind == "cmdb_item":
            graph.replace("cmdb_items", records.identifier("ci", fields["instance"], fields["sys_id"]),
                      {**{n: fields[n] for n in ("instance", "sys_id", "name", "sys_class_name", "operational_status")},
                       **origin}, evidence)
        else:
            graph.replace("cmdb_relationships", records.identifier("rel", fields["instance"], fields["sys_id"]),
                      {"instance": fields["instance"], "sys_id": fields["sys_id"], "type": fields["type"], "parent_sys_id": fields["parent"],
                       "child_sys_id": fields["child"], **origin}, evidence)
    link_cmdb(graph)
    reference_cis(graph, reader, structured)
    for (path, _, receipt_id, lines), _ in prose:
        statements(graph, reader, path, lines)
    learned(graph, reader, learning_snapshot)
    resolve(graph)
    catalog_revisions(graph, connection)
    graph.documents = sorted((path, receipt_id, source_hash) for path, (source_hash, receipt_id, _) in reader.known.items())
    return graph, len(structured), len(prose)


def link_cmdb(graph):
    """Join each relationship to the items it names and add ``depends_on`` edges for dependency types."""
    items = {(row["instance"], row["sys_id"]): key for key, row in graph.rows["cmdb_items"].items()}
    for key, row in sorted(graph.rows["cmdb_relationships"].items()):
        row["parent_item_id"] = items.get((row["instance"], row["parent_sys_id"]))
        row["child_item_id"] = items.get((row["instance"], row["child_sys_id"]))
        way = records.relation_edge(row["type"])
        if way and row["parent_item_id"] and row["child_item_id"]:
            source, target = ((row["parent_item_id"], row["child_item_id"]) if way == "parent-to-child"
                              else (row["child_item_id"], row["parent_item_id"]))
            graph.edge("depends_on", source, target, sorted(graph.evidence[key].items())[0][1])


def reference_cis(graph, reader, structured):
    """``references_ci`` edges from a work item to each CMDB item that it names (a ServiceNow ``cmdb_ci`` field, or an
    explicit ``Affects CI:`` line of a ticket or record body), by sys_id, else by name.

    A ServiceNow record names items of its own instance only. A Jira ticket carries no instance, so it may name an
    item of any instance, but only when exactly one item answers. A reference that names nothing, or two items, is
    counted unresolved and gets no edge."""
    items = graph.rows["cmdb_items"]
    for (path, _, _, lines), (kind, fields) in structured:
        if kind != "work_item" or not fields["ci_refs"]:
            continue
        key = records.identifier("wi", fields["system"], fields["instance"], fields["ref"])
        if graph.rows["work_items"].get(key) is None or sorted(graph.evidence[key])[0].split("#")[0] != path:
            continue
        scope = [(k, row) for k, row in sorted(items.items())
                 if not fields["instance"] or row["instance"] == fields["instance"]]
        for reference in fields["ci_refs"]:
            found = [k for k, row in scope if row["sys_id"] == reference] or [
                k for k, row in scope if records.normal(row["name"]) == records.normal(reference)]
            if len(found) != 1:
                graph.unresolved += 1
                continue
            graph.edge("references_ci", key, found[0], sorted(graph.evidence[key].items())[0][1])


def statements(graph, reader, path, lines, scope=None, evidence_for=None, extra=None):
    """Process and domain facts of the labelled statement lines of one prose document.

    A ``Process:`` line opens (or reuses) a process for the lines after it; ``Actor:`` / ``Role:`` /
    ``System:`` / ``Feed:`` lines join it (``participates_in``), ``Rule:`` / ``Governed by:`` lines govern it
    (``governed_by``), and ``Depends on:`` / ``Uses CI:`` lines are resolved after every document is read."""
    current, code = scope, records.fenced_lines(lines)
    for number, text in lines:
        found = None if number in code else records.statement(text)
        if found is None:
            continue
        label, value = found
        evidence = evidence_for(number) if evidence_for else reader.evidence(path, number, extra=extra)
        if evidence is None:
            continue
        if label in records.PROCESS_LABELS:
            current = graph.add("business_processes", records.identifier("bp", records.normal(value)),
                                {"name": value, "kind": records.PROCESS_LABELS[label]}, evidence)
        elif label in records.ENTITY_LABELS or label in records.RULE_LABELS:
            kind = records.ENTITY_LABELS.get(label, "rule")
            entity = graph.add("domain_entities", records.identifier("de", kind, records.normal(value)),
                               {"name": value, "kind": kind}, evidence)
            if current is not None:
                graph.edge(*(("governed_by", current, entity) if kind == "rule"
                             else ("participates_in", entity, current)), evidence)
        elif current is not None:
            graph.pending.append((label, current, value, evidence))


def learned(graph, reader, snapshot):
    """Statements of accepted agent learnings, each cited to corpus ``path#line-N`` locators the index holds.

    A learning whose summary is a labelled statement is read like a document line, in the process its ``scope``
    names. Every citation the index holds becomes evidence of what it asserts (the first is the main locator);
    a citation outside the selection is skipped, and a learning none resolve adds nothing. The evidence carries
    the learning's attribution (ID, summary, actor, time, basis), is marked ``agent-generated`` (low confidence) and
    so never reads as source text. Unaccepted learnings add nothing."""
    if snapshot is None:
        return
    for record in snapshot.learnings:
        if snapshot.disposition(record["learning_id"]) != "accepted":
            continue
        extra = ("agent-generated", ["Accepted agent learning " + record["learning_id"]])
        found = []
        for citation in record["citations"]:
            path, _, line = citation["locator"].rpartition("#line-") if citation["type"] == "corpus" else ("", "", "")
            evidence = reader.evidence(path, int(line), extra=extra) if line.isdigit() else None
            if evidence is not None:
                found.append(evidence)
        if not found:
            continue
        attribution = {"learning_id": record["learning_id"], "summary": record["summary"], "actor": record["actor"],
                       "recorded_at": record["recorded_at"], "basis": record["basis"], "kind": record["kind"]}
        evidence = {**found[0], "attribution": attribution,
                    "also": [{**other, "attribution": attribution} for other in found[1:]]}
        scope = next((key for key, row in sorted(graph.rows["business_processes"].items())
                      if record["scope"] and records.normal(row["name"]) == records.normal(record["scope"])), None)
        statements(graph, reader, evidence["path"], [(1, record["summary"])], scope, lambda _n, found=evidence: found)


def resolve(graph):
    """Resolve ``Depends on:`` and ``Uses CI:`` statements to the one node named exactly.

    A name that matches no node, or more than one (two CIs with one name, a process and an entity), is counted
    unresolved and gets no edge."""
    def named(table, *columns):
        found = {}
        for key, row in sorted(graph.rows[table].items()):
            for column in columns:
                found.setdefault(records.normal(row[column]), set()).add(key)
        return found
    processes, entities = named("business_processes", "name"), named("domain_entities", "name")
    items = named("cmdb_items", "name", "sys_id")
    for label, source, value, evidence in graph.pending:
        name = records.normal(value)
        candidates = (processes.get(name, set()) | entities.get(name, set()) if label == "depends on"
                      else items.get(name, set())) - {source}
        if len(candidates) != 1:
            graph.unresolved += 1
        else:
            graph.edge("depends_on" if label == "depends on" else "references_ci", source, next(iter(candidates)),
                       evidence)


def catalog_revisions(graph, connection):
    """Older receipts the catalog's ``version-of`` chain says each current work item replaced (``supersedes``)."""
    replaced = {}
    for row in connection.execute("SELECT receipt_id,superseded_by_receipt,replacement_path,published_at "
                                  "FROM superseded_receipts ORDER BY receipt_id"):
        replaced.setdefault(row["replacement_path"], []).append(row)
    for key, row in sorted(graph.rows["work_items"].items()):
        head = sorted(graph.evidence[key].items())[0][1]
        history = graph.revisions[key]
        for old in replaced.get(head["path"], ()):
            history.setdefault(old["receipt_id"], {"state": "superseded", "superseded_by": old["superseded_by_receipt"],
                                                   "published_at": old["published_at"], "locator": head["locator"]})
        for receipt_id, revision in sorted(history.items()):
            if revision["state"] == "superseded":
                graph.edge("supersedes", key, records.identifier("rev", key, receipt_id), head)


# ---------------------------------------------------------------------------------------- writing

COLUMNS = {
    "work_items": ("system", "instance", "type", "ref", "title", "status", "updated", "ci_refs", "collector_receipt",
                   "observed_at", "upstream_effective_at", "scan_completeness"),
    "cmdb_items": ("instance", "sys_id", "name", "sys_class_name", "operational_status", "collector_receipt", "observed_at",
                   "upstream_effective_at", "scan_completeness"),
    "cmdb_relationships": ("instance", "sys_id", "type", "parent_sys_id", "child_sys_id", "parent_item_id", "child_item_id",
                           "collector_receipt", "observed_at", "upstream_effective_at", "scan_completeness"),
    "business_processes": ("name", "kind"),
    "domain_entities": ("name", "kind"),
    "ontology_edges": ("edge_type", "from_id", "to_id"),
}


def attributions(item):
    """The learnings asserting an evidence row, in learning-ID order so a rebuild is identical."""
    return sorted(item["attributions"], key=lambda found: found["learning_id"])


def write(connection, graph):
    for table, columns in COLUMNS.items():
        for key, row in sorted(graph.rows[table].items()):
            evidence = [item for _, item in sorted(graph.evidence[key].items())]
            main = evidence[0]
            values = [key, *(row.get(column) for column in columns), main["receipt_id"], main["path"],
                      main["locator"], main["source_hash"], canonical(merged(evidence)), correction_of(evidence)]
            marks = ",".join("?" * len(values))
            connection.execute(f"INSERT INTO {table} (id,{','.join(columns)},receipt_id,path,locator,source_hash,"
                               f"confidence,correction_status) VALUES ({marks})", values)
            connection.executemany(
                "INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [(key, item["locator"], item["receipt_id"], item["path"], item["source_hash"],
                  canonical(item["confidence"]), item["correction_status"],
                  canonical(attributions(item)[0]) if item["attributions"] else None, int(bool(item.get("whole"))),
                  canonical(item.get("open_corrections", [])), canonical(item.get("learnings", [])),
                  canonical(attributions(item)))
                 for item in evidence])
    connection.executemany("INSERT INTO projected_documents VALUES (?,?,?)", graph.documents)
    for key, history in sorted(graph.revisions.items()):
        if key in graph.rows["work_items"]:
            connection.executemany(
                "INSERT INTO work_item_revisions VALUES (?,?,?,?,?,?,?)",
                [(records.identifier("rev", key, receipt_id), key, receipt_id, revision["state"],
                  revision["superseded_by"], revision["published_at"], revision["locator"])
                 for receipt_id, revision in sorted(history.items())])


def counts(connection):
    return {name: connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in (*NODES, "work_item_revisions", "ontology_edges", "evidence")}


def build(root, manifest, db, config, manifest_hash, *, silver=None):
    """Publish the projection of the fresh index at ``db``; the prior projection stays if anything fails.

    Publication stays strict: it needs a current index (no pending documents), unlike reads of the result."""
    silver = Path(silver) if silver else location(db)
    if no_symlinks(silver) != silver or silver == db:
        fail("The projection must be its own regular file beside the index")
    with publication_lock(silver):
        with open_index(root, manifest, db, config, manifest_hash, reuse=True) as (connection, stale):
            reasons = stale()
            if reasons:
                fail("Index is stale; run build first. " + "; ".join(reasons))
            correction_snapshot, learning_snapshot = overlays(root)
            expected = expected_metadata(index_metadata(connection), correction_snapshot, learning_snapshot)
            graph, structured, prose = gather(root, connection, correction_snapshot, learning_snapshot)
            temporary = silver.with_name(f".{silver.name}.build-{uuid.uuid4().hex}.sqlite3")
            target = None
            try:
                os.close(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                target = sqlite3.connect(temporary)
                target.execute("PRAGMA foreign_keys=ON")
                target.execute("PRAGMA journal_mode=OFF")
                target.execute(f"PRAGMA application_id={APPLICATION_ID}")
                target.execute(f"PRAGMA user_version={SCHEMA}")
                target.executescript(DDL)
                target.executemany("INSERT INTO metadata VALUES (?,?)", sorted(expected.items()))
                write(target, graph)
                target.commit()
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    fail("Projection integrity check failed")
                if target.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    fail("Projection relationship validation failed")
                result = {"command": "silver-build", "database": str(silver), "structured_documents": structured,
                          "prose_documents": prose, "unresolved_references": graph.unresolved, **counts(target)}
                target.close()
                target = None
                correction_now, learning_now = overlays(root)
                if (load_manifest(manifest, root)[1] != manifest_hash or stale()
                        or expected_metadata(index_metadata(connection), correction_now, learning_now) != expected):
                    fail("Index or overlays changed during the projection build; prior projection preserved, retry")
                with temporary.open("rb") as handle:
                    os.fsync(handle.fileno())
                os.replace(temporary, silver)
                return result
            finally:
                if target is not None:
                    target.close()
                temporary.unlink(missing_ok=True)


# ---------------------------------------------------------------------------------------- reading

# The row's cited text, or the only learning that asserts it, is no longer current.
WITHHOLD = ("superseded", "source-changed", "withdrawn", "learning-revoked")
FLAG = ("corrections-changed", "learnings-changed")       # newer, unprojected review of the cited locator
LISTED = 20


class Currency:
    """What the published projection has not caught up with, and which of its rows that touches.

    The projection is a snapshot: new manifest entries, newly indexed receipts and newer corrections or learnings
    never make it unreadable. They are reported as ``pending`` and checked per row (``reasons``): a row whose cited
    receipt was superseded or deselected, or whose source hash changed, is withheld; a row whose cited locator has
    different open corrections, or a different set of accepted learnings, than it was built with is flagged."""

    def __init__(self, target, connection, config, correction_snapshot, learning_snapshot, differing,
                 contradiction_snapshot=None, question_snapshot=None):
        self.target, self.differing = target, differing
        # Active agent contradictions are read now, never projected: recording or disposing of one needs no rebuild.
        self.contradiction_state = ("absent" if contradiction_snapshot is None
                                    else contradiction_snapshot.state["state_token"])
        found = contradictions.place(connection, contradiction_snapshot)
        self.contradicting = corrections.sections(connection, found)
        self.contradicting_path = {}
        for section_id, here in self.contradicting.items():
            path = connection.execute("SELECT path FROM sections WHERE id=?", (section_id,)).fetchone()[0]
            self.contradicting_path.setdefault(path, {}).update({p["entry"]["contradiction_id"]: p["entry"] for p in here})
        selected = {item["path"]: item for item in config.get("renditions", [])}
        projected = {row[0]: row[1:] for row in target.execute("SELECT path,receipt_id,source_hash FROM projected_documents")}
        indexed = {path for (path,) in connection.execute("SELECT path FROM rendition_documents")}
        hashes = dict(connection.execute("SELECT path,hash FROM documents"))
        self.superseded = {row[0] for row in connection.execute("SELECT receipt_id FROM superseded_receipts")}
        pending = sorted((set(selected) | indexed) - set(projected))
        gone = sorted(set(projected) - set(selected))
        self.pending = {"documents": len(pending), "paths": pending[:LISTED], "truncated": len(pending) > LISTED,
                        "deselected": len(gone), "deselected_paths": gone[:LISTED]}
        self.projected = projected
        self.selected, self.indexed_hash = selected, hashes
        self.connection = connection
        placements = corrections.place(connection, correction_snapshot)
        self.by_section = corrections.sections(connection, placements)
        self.by_path = {}
        for section_id, found in self.by_section.items():
            path = connection.execute("SELECT path FROM sections WHERE id=?", (section_id,)).fetchone()[0]
            self.by_path.setdefault(path, set()).update(p["entry"]["correction_id"] for p in found if p["open"])
        self.disposition = ({} if learning_snapshot is None else
                            {r["learning_id"]: learning_snapshot.disposition(r["learning_id"])
                             for r in learning_snapshot.learnings})
        self.accepted = {}
        for record in (learning_snapshot.learnings if learning_snapshot is not None else ()):
            if learning_snapshot.disposition(record["learning_id"]) == "accepted":
                for citation in record["citations"]:
                    if citation["type"] == "corpus":
                        self.accepted.setdefault(citation["locator"], set()).add(record["learning_id"])
        self.cache = {}
        # Unresolved human questions are read live and never part of the projection: a reader sees that a
        # decision is pending beside every node whose evidence cites the questioned claim.
        self.question_state = "absent" if question_snapshot is None else question_snapshot.state["state_token"]
        asked = corrections.sections(connection, open_questions.place(connection, question_snapshot))
        self.asked_by_section = {key: {p["entry"]["question_id"] for p in found} for key, found in asked.items()}
        self.asked_by_path = {}
        for section_id, ids in self.asked_by_section.items():
            path = connection.execute("SELECT path FROM sections WHERE id=?", (section_id,)).fetchone()[0]
            self.asked_by_path.setdefault(path, set()).update(ids)

    def questions_now(self, owner):
        """IDs of the active open questions that cite text the evidence of ``owner`` rests on."""
        found = set()
        for row in self.target.execute("SELECT locator,path,whole FROM evidence WHERE owner_id=?", (owner,)):
            if row["whole"]:
                found |= self.asked_by_path.get(row["path"], set())
                continue
            section = self.connection.execute(
                "SELECT s.id FROM aliases a JOIN sections s ON s.id=a.section_id WHERE a.locator=?",
                (row["locator"],)).fetchone()
            if section:
                found |= self.asked_by_section.get(section["id"], set())
        return sorted(found)

    def open_now(self, row):
        if row["whole"]:
            return self.by_path.get(row["path"], set())
        section = self.connection.execute(
            "SELECT s.id FROM aliases a JOIN sections s ON s.id=a.section_id WHERE a.locator=?",
            (row["locator"],)).fetchone()
        return {p["entry"]["correction_id"] for p in self.by_section.get(section["id"], []) if p["open"]} if section else set()

    def contradictions_of(self, row):
        """``{contradiction ID: entry}`` of the active contradictions placed on the evidence ``row``."""
        if row["whole"]:
            return self.contradicting_path.get(row["path"], {})
        section = self.connection.execute(
            "SELECT s.id FROM aliases a JOIN sections s ON s.id=a.section_id WHERE a.locator=?",
            (row["locator"],)).fetchone()
        return {p["entry"]["contradiction_id"]: p["entry"] for p in self.contradicting.get(section["id"], [])
                } if section else {}

    def row_reasons(self, row):
        reasons = []
        path = row["path"]
        if row["receipt_id"] in self.superseded:
            reasons.append("superseded")
        if path not in self.selected or path not in self.indexed_hash:
            reasons.append("withdrawn")  # deselected in the manifest, or gone from the published index
        elif self.selected[path]["sha256"] != row["source_hash"] or self.indexed_hash[path] != row["source_hash"]:
            reasons.append("source-changed")
        if "withdrawn" not in reasons and set(json.loads(row["open_corrections"])) != self.open_now(row):
            reasons.append("corrections-changed")
        now = self.accepted.get(row["locator"], set()) | self.accepted.get(path, set())
        if set(json.loads(row["learnings"])) != now:
            reasons.append("learnings-changed")
        asserted = [a["learning_id"] for a in json.loads(row["attributions"])]
        if asserted and all(self.disposition.get(learning) != "accepted" for learning in asserted):
            reasons.append("learning-revoked")  # every learning asserting it was rejected, retracted, superseded or lost
        return reasons

    def reasons(self, owner):
        """The reasons any evidence of ``owner`` is behind the sources, in a fixed order, without repeats."""
        if owner not in self.cache:
            found, rows = set(), []
            for row in self.target.execute("SELECT * FROM evidence WHERE owner_id=? ORDER BY locator", (owner,)):
                rows.append(self.row_reasons(row))
            for reasons in rows:
                found.update(reasons)
            # A node asserted only by learnings that are no longer accepted is withheld; one that still has other
            # evidence stays, flagged, so a revoked learning cannot hide what a source document still says.
            if "learning-revoked" in found and not all("learning-revoked" in reasons for reasons in rows):
                found.discard("learning-revoked")
                found.add("learnings-changed")
            self.cache[owner] = [reason for reason in (*WITHHOLD, *FLAG) if reason in found]
        return self.cache[owner]

    def withheld(self, owner):
        return any(reason in WITHHOLD for reason in self.reasons(owner))

    def summary(self):
        return {"projection_current": not self.differing and not self.pending["documents"]
                and not self.pending["deselected"],
                "metadata_differs": self.differing, "pending": self.pending,
                "note": "Rows are served from the last published projection. Pending documents are not in it yet; "
                        "a row whose cited receipt was superseded or deselected, or whose source hash changed, is "
                        "withheld; one with newer corrections or accepted-learning changes is flagged `behind`. "
                        "Unreviewed learnings never affect it. Run silver build to catch up."}


@contextmanager
def open_projection(root, manifest, db, config, manifest_hash, *, silver=None):
    """Yield ``(index connection, projection connection, Currency)`` for the last published projection.

    Refused: a missing or foreign file, one written by other code, and one built for another audience, policy
    fingerprint or corpus than the *live* ones (``live_boundary``, read from the instance now, not from the index, so
    a changed boundary is refused before any index rebuild). Not refused: new documents, a deselection, a changed
    manifest, a rebuilt index, newer corrections or learnings; ``Currency`` reports them (``projection_current`` is
    false) and judges each row."""
    silver = Path(silver) if silver else location(db)
    if not silver.is_file():
        fail(f"Silver projection missing: {silver}; run silver build")
    no_symlinks(silver)
    with closing(readonly(db)) as connection:
        target = sqlite3.connect(f"file:{silver}?mode=ro", uri=True)
        target.row_factory = sqlite3.Row
        try:
            if (target.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                    or target.execute("PRAGMA user_version").fetchone()[0] != SCHEMA):
                fail(f"Refusing non-projection database or unsupported schema: {silver}")
            actual = dict(target.execute("SELECT key,value FROM metadata"))
            live = live_boundary(root, config)
            refused = sorted(key for key, value in live.items() if actual.get(key) != value)
            if actual.get("schema_version") != str(SCHEMA) or actual.get("engine_fingerprint") != engine_fingerprint():
                refused.append("engine_fingerprint")
            if refused:
                fail("Silver projection was built by other code or for another audience, policy or corpus than this "
                     "instance now has; run silver build. changed: " + ", ".join(sorted(set(refused))))
            correction_snapshot, learning_snapshot = overlays(root)
            expected = {**expected_metadata(index_metadata(connection), correction_snapshot, learning_snapshot),
                        "index.manifest_hash": manifest_hash}
            differing = sorted(key for key in {*actual, *expected} if actual.get(key) != expected.get(key))
            yield connection, target, Currency(target, connection, config, correction_snapshot, learning_snapshot,
                                               differing, contradictions.load(root), open_questions.load(root))
        finally:
            target.close()


def target_locator(root, silver_id, manifest=None, db=None):
    """The indexed line a live Silver node or edge cites, for a correction or contradiction that targets ``silver_id``.

    Read from the last published projection under the same currency rules as the queries: an unknown ID, a work-item
    revision, or a node or edge whose cited source changed, was superseded or deselected (withheld) is refused."""
    manifest, config, manifest_hash, db = published.resolve(root, manifest, db)
    with open_projection(root, manifest, db, config, manifest_hash) as (_, target, currency):
        for table in (*silver_queries.TYPES, "ontology_edges", "cmdb_relationships"):
            row = target.execute(f"SELECT id,locator FROM {table} WHERE id=?", (silver_id,)).fetchone()
            if row is not None:
                if currency.withheld(silver_id):
                    fail(f"Silver ID {silver_id} is withheld: its cited source changed or was deselected; run silver build")
                return row["locator"]
    fail(f"No live Silver node or edge has ID {silver_id}")


def live_boundary(root, config):
    """The audience, policy fingerprint and corpus root the instance has now (not the published index's copy)."""
    try:
        return {"index.audience": policy.for_root(root)[0]["audience"],
                "index.policy_hash": policy.fingerprint(root),
                "index.corpus_root": policy.logical_corpus_root(root)}
    except ValueError as error:
        fail(str(error))


def evidence_of(target, owner):
    return [{"locator": row["locator"], "receipt_id": row["receipt_id"], "source_hash": row["source_hash"],
             "confidence": confidence.codes(json.loads(row["confidence"])),
             "correction_status": row["correction_status"],
             **({"attribution": json.loads(row["attribution"]),
                 "attributions": json.loads(row["attributions"])} if row["attribution"] else {})}
            for row in target.execute("SELECT * FROM evidence WHERE owner_id=? ORDER BY locator", (owner,))]


def view(target, table, row):
    value = {key: row[key] for key in row.keys() if key not in ("confidence", "receipt_id", "path", "source_hash")}
    value["confidence"] = confidence.codes(json.loads(row["confidence"]))
    value["evidence"] = evidence_of(target, row["id"])
    return value


NAMES = {"work_items": "title", "cmdb_items": "name", "cmdb_relationships": "type",
         "business_processes": "name", "domain_entities": "name"}


def label_of(target, node_id):
    for table, column in (("work_items", "ref"), ("cmdb_items", "name"), ("business_processes", "name"),
                          ("domain_entities", "name"), ("work_item_revisions", "receipt_id")):
        row = target.execute(f"SELECT {column} FROM {table} WHERE id=?", (node_id,)).fetchone()
        if row is not None:
            return row[0]
    return None


def query(target, table, *, text=None, node=None, limit=10, currency=None):
    """Rows of ``table`` whose name or title contains ``text`` (whole words, case folded), each with its
    evidence, confidence and open-correction status; with ``node`` the one row of that ID. Nodes carry
    every edge touching them (``edges``), so one call answers who participates in, governs or depends on a node.

    With ``currency`` (from ``open_projection``) each row is judged against the sources it cites: a row, or an edge,
    whose cited receipt was superseded or deselected or whose source hash changed is withheld and counted in
    ``withheld``; one with newer corrections or accepted-learning changes stays and carries ``behind`` (the reasons).
    The result's ``projection`` says what is pending, so an old row is served and a new document is reported."""
    if table not in NAMES:
        fail("--table must be one of " + ", ".join(NAMES))
    if type(limit) is not int or not 1 <= limit <= 100:
        fail("--limit must be between 1 and 100")
    column = NAMES[table]
    rows, withheld = [], 0
    for row in target.execute(f"SELECT * FROM {table} ORDER BY id"):
        if ((node is not None and row["id"] != node) or (text is not None and records.normal(text) not in records.normal(
                " ".join(str(row[c]) for c in (column, *(("ref",) if table == "work_items" else ())))))):
            continue
        if currency is not None and currency.withheld(row["id"]):
            withheld += 1
            continue
        rows.append(row)
    shown = []
    for row in rows[:limit]:
        item = view(target, table, row)
        if currency is not None and currency.reasons(row["id"]):
            item["behind"] = currency.reasons(row["id"])
        item["edges"] = []
        for edge in target.execute("SELECT * FROM ontology_edges WHERE from_id=? OR to_id=? ORDER BY id",
                                   (row["id"], row["id"])):
            other = edge["to_id"] if edge["from_id"] == row["id"] else edge["from_id"]
            if currency is not None and (currency.withheld(edge["id"]) or currency.withheld(other)):
                continue
            entry = {"edge_type": edge["edge_type"], "direction": "out" if edge["from_id"] == row["id"] else "in",
                     "other_id": other, "other": label_of(target, other),
                     "confidence": confidence.codes(json.loads(edge["confidence"])),
                     "correction_status": edge["correction_status"], "evidence": evidence_of(target, edge["id"])}
            if currency is not None and currency.reasons(edge["id"]):
                entry["behind"] = currency.reasons(edge["id"])
            item["edges"].append(entry)
        shown.append(item)
    result = {"table": table, "matching": len(rows), "rows": shown, "truncated": len(rows) > limit,
              "withheld": withheld}
    if currency is not None:
        result["projection"] = currency.summary()
    return result


def read(args, target, currency):
    """The result of the read-only command ``args`` names, served from the last published projection."""
    page = {"limit": args.limit, "after": args.after, "expected_state": args.expected_state} if hasattr(args, "after") else {}
    if args.command == "status":
        return {"command": "silver-status", **counts(target), "projection": currency.summary()}
    if args.command == "query":
        return {"command": "silver-query", **query(target, args.table, text=args.text, node=args.id,
                                                    limit=args.limit, currency=currency)}
    if args.command == "context":
        return silver_queries.context(target, currency, text=args.text, node_id=args.id, kind=args.kind, **page)
    if args.command == "work-items":
        return silver_queries.work_items(target, currency, system=args.system, status=args.status,
                                         component=args.component, process=args.process, since=args.since,
                                         until=args.until, **page)
    return silver_queries.graph(target, currency, node_id=args.id, name=args.name, hops=args.hops,
                                direction=args.direction, edge_types=args.edge_types, **page)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--db", type=Path, help="the context index; the projection sits beside it")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build")
    commands.add_parser("status")
    ask = commands.add_parser("query", help="Read-only rows with evidence from the last published projection; reports pending documents")
    ask.add_argument("--table", choices=sorted(NAMES), required=True)
    ask.add_argument("--text", help="whole-phrase match on the name, title or reference")
    ask.add_argument("--id")
    ask.add_argument("--limit", type=int, default=10)
    bounded = argparse.ArgumentParser(add_help=False)
    bounded.add_argument("--limit", type=int, default=silver_queries.DEFAULT_LIMIT)
    bounded.add_argument("--after", help="the next_after of the previous page (needs --expected-state)")
    bounded.add_argument("--expected-state", help="the state_token of the previous page; a changed result refuses")
    bounded.add_argument("--max-output-chars", type=int, default=60000,
                         help="refuse, never truncate, a result whose serialized form is longer (default: 60000)")
    around = commands.add_parser("context", parents=[bounded], help="Business processes, entities, rules, systems and "
                                 "CMDB items with their relations, each with locator, confidence and corrections")
    around.add_argument("--text", help="whole-phrase match on the name")
    around.add_argument("--id")
    around.add_argument("--kind", choices=silver_queries.CONTEXT_KINDS)
    items = commands.add_parser("work-items", parents=[bounded], help="Jira and ServiceNow work items by system, "
                                "status, component (CMDB item), business process and effective time window")
    items.add_argument("--system", choices=("jira", "servicenow"))
    items.add_argument("--status")
    items.add_argument("--component", help="a CMDB item ID, name or sys_id the work item references")
    items.add_argument("--process", help="a business process ID or name whose CMDB items the work item references")
    items.add_argument("--since", help="effective at or after this ISO date or timestamp")
    items.add_argument("--until", help="effective before the end of this date, or at this timestamp")
    walk = commands.add_parser("graph", parents=[bounded], help="Nodes within 1..%d hops of one node over ontology "
                               "edges and CMDB relationships" % silver_queries.MAX_HOPS)
    walk.add_argument("--id")
    walk.add_argument("--name", help="an exact name, reference or sys_id that picks one node")
    walk.add_argument("--hops", type=int, default=1)
    walk.add_argument("--direction", choices=silver_queries.DIRECTIONS, default="both")
    walk.add_argument("--edge-type", action="append", dest="edge_types", choices=silver_queries.EDGE_TYPES)
    args = parser.parse_args(argv)
    try:
        root = no_symlinks(args.root)
        manifest, config, manifest_hash, db = published.resolve(root, args.manifest, args.db)
        if args.command == "build":
            result = build(root, manifest, db, config, manifest_hash)
        else:
            with open_projection(root, manifest, db, config, manifest_hash) as (_, target, currency):
                result = read(args, target, currency)
        output = json.dumps({"notice": NOTICE, **result}, ensure_ascii=False) + "\n"
        budget = getattr(args, "max_output_chars", None)
        if budget is not None and (budget < 1 or len(output) > budget):
            fail(f"Complete serialized output requires {len(output)} characters; --max-output-chars is {budget}. "
                 "Increase the budget (at least 1) or narrow the filters or --limit. Nothing has been truncated.")
        sys.stdout.write(output)
        return 0
    except (IndexError_, OSError, UnicodeError, ValueError, sqlite3.Error) as error:
        print(f"silver: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
