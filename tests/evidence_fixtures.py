"""Synthetic ``collector.batch/v1`` batches: Jira tickets, ServiceNow ITSM/KB records and CMDB JSON.

Every value is invented. The builder mirrors the Collector's canonical manifest and ``batch_id`` rules, so a
batch built here is exactly what ``collector export evidence-batch`` stages, without importing the Collector.
"""
import hashlib
import json
from pathlib import Path

from tools.intake import evidence

PROFILE = "example-program"
AUDIENCE = "example-engineering"
PRODUCER = "coll-" + "a" * 24
INSTANCE = "https://itsm.example.invalid"
FLOOR = {"source_scope": "internal", "cui": False, "markings": []}


def canonical(value):
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def receipt_id(number):
    return "rcpt-%024x" % number


def key(name):
    return hashlib.sha256(name.encode()).hexdigest()[:24]


class Blob:
    def __init__(self, role, filename, mime, data, **extra):
        self.role, self.filename, self.mime, self.data, self.extra = role, filename, mime, data, extra

    def entry(self, retained=True):
        digest = hashlib.sha256(self.data).hexdigest()
        return {"role": self.role, "filename": self.filename, "mime": self.mime, "sha256": digest,
                "byte_length": len(self.data), "retained": retained,
                "path": "blobs/sha256/%s/%s" % (digest[:2], digest) if retained else None, **self.extra}


def ticket(issue, status, summary, description, updated, comments=()):
    """A Collector ``normalized-ticket`` (``description_text``, ``comments[*].body_text``; the_collector
    ``connectors/atlassian.py``), with the fields this toolkit does not read left out."""
    return canonical({"key": issue, "url": "https://tracker.example.invalid/browse/" + issue, "summary": summary,
                      "type": "Bug", "status": status, "priority": "Medium", "created": updated, "updated": updated,
                      "description_text": description, "acceptance_criteria_text": None, "custom_fields": {},
                      "comments": [{"id": str(n), "author": "Example Author", "created": updated, "body_text": text}
                                   for n, text in enumerate(comments, 1)]})


def jira_event(seq, number, issue, status, updated, *, correction_of=None, complete=True, summary=None,
               description="Customers see a duplicate invoice line after a manual retry.", comments=()):
    summary = summary or "Duplicate invoice line after retry (" + issue + ")"
    body = ticket(issue, status, summary, description, updated, comments)
    markdown = ("# %s\n\nStatus: %s\n\n%s\n" % (summary, status, description)).encode()
    raw = canonical({"key": issue, "fields": {"status": status}})
    blobs = [Blob("artifact", issue + ".json", "application/json", raw),
             Blob("rendition:markdown", issue + ".md", "text/markdown", markdown),
             Blob("rendition:normalized-ticket", issue + ".ticket.json", "application/json", body)]
    return event(seq, number, "jira", "jira", issue, updated, issue + ".v" + status, blobs,
                 locator="https://tracker.example.invalid/browse/" + issue, correction_of=correction_of,
                 complete=complete, instance=None)


def servicenow_event(seq, number, table, sys_id, fields, updated, *, correction_of=None, complete=True,
                     markdown=None, attachments=(), instance=INSTANCE):
    record = {"table": table, "sys_id": sys_id, "number": fields.get("number", ""), "instance": instance,
              "locator": "%s/%s.do?sys_id=%s" % (instance, table, sys_id), "fields": fields,
              "upstream_version": "%d@%s" % (seq, updated)}
    stem = "%s-%s" % (table, sys_id)
    blobs = [Blob("artifact", stem + ".json", "application/json", canonical({"sys_id": sys_id, **fields})),
             Blob("rendition:structured-record", stem + ".record.json", "application/json", canonical(record))]
    if markdown is not None:
        blobs.append(Blob("rendition:markdown", stem + ".md", "text/markdown", markdown.encode()))
    for name, data in attachments:
        blobs.append(Blob("attachment", name, "application/octet-stream", data, attachment_id="att-" + name))
    return event(seq, number, "servicenow", "servicenow", table + "/" + sys_id, updated, record["upstream_version"],
                 blobs, locator=record["locator"], correction_of=correction_of, complete=complete,
                 instance=instance)


def event(seq, number, connector, system, upstream_id, updated, version, blobs, *, locator, correction_of,
          complete, instance, handling=None):
    return {"seq": seq, "observed_at": "2027-01-15T10:00:%02dZ" % seq, "upstream_effective_at": updated,
            "upstream_key": key(system + upstream_id), "origin": {
                "connector": connector, "kind": "declared-remote", "system": system, "instance": instance,
                "upstream_id": upstream_id, "locator": locator},
            "upstream_version": version, "receipt_id": receipt_id(number),
            "correction_of": receipt_id(correction_of) if correction_of else None,
            "classification": "material" if correction_of else "initial", "changed_fields": [],
            "changed_sections": [], "scan_completeness": "complete" if complete else "partial",
            "handling": handling or {"cui": False, "markings": [], "detected_banner": None,
                                     "source_scope": "internal"},
            "files": [b.entry() for b in blobs], "_blobs": blobs}


def write(directory, events, *, profile=PROFILE, audience=AUDIENCE, floor=None, corrupt=None):
    """Write a batch directory. ``events`` come from the builders; returns the manifest dict."""
    directory = Path(directory)
    (directory / "blobs").mkdir(parents=True, exist_ok=True)
    manifest_events = []
    for item in events:
        item = dict(item)
        for blob in item.pop("_blobs"):
            path = directory / blob.entry()["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob.data)
        manifest_events.append(item)
    body = {"schema": evidence.SCHEMA, "producer": {"product": "the_collector", "collector_id": PRODUCER},
            "profile": profile, "audience": audience, "consumer": "example-librarian",
            "handling_floor": floor or FLOOR,
            "window": {"from_seq": min(e["seq"] for e in manifest_events),
                       "to_seq": max(e["seq"] for e in manifest_events)},
            "scan_completeness": "complete" if all(e["scan_completeness"] == "complete"
                                                   for e in manifest_events) else "partial",
            "events": manifest_events}
    manifest = {"batch_id": evidence.batch_id(body), **body}
    (directory / evidence.MANIFEST).write_bytes(canonical(manifest))
    return manifest


def cmdb_events(first_seq=10, first_number=40):
    ci = servicenow_event(first_seq, first_number, "cmdb_ci", "ci0001",
                          {"name": "invoice-service", "sys_class_name": "cmdb_ci_appl",
                           "operational_status": "1"}, "2027-01-10T08:00:00Z")
    rel = servicenow_event(first_seq + 1, first_number + 1, "cmdb_rel_ci", "rel0001",
                           {"parent": "ci0001", "child": "ci0002", "type": "Depends on::Used by"},
                           "2027-01-10T08:05:00Z")
    return [ci, rel]
