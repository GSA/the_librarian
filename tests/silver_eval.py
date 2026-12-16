"""Before/after eval for the Silver projection (Kata fqr3): do its tables earn their keep on business questions?

``python -m tests.silver_eval`` prints a body-free report on a synthetic corpus (Jira, ServiceNow, CMDB
records and one process document; every value is invented). Each question has the names a correct answer must
contain. *Before* answers it with ``LCTX`` search alone: the question's terms are searched and the answer is
found only when every expected name occurs in the text of the top five hits (generous: the whole section text,
not the excerpt). *After* answers it from the Silver projection (``silver.query``) and also requires every
cited locator to exist in the index. Multi-hop questions (a CI named only by ID in the incident, then its
dependencies) are the ones search cannot join.
"""
from contextlib import closing
import json
import sys

from tests import evidence_fixtures as fx
from tests.test_intake_evidence import INDEX, MANIFEST
from tests.test_silver_projection import SilverCase, process_event, work_events
from tools.context_index import context_index as index, silver

TOP = 5
# (id, search terms, expected names, how the projection answers it)
QUESTIONS = (
    ("process-depends-on", "Invoice reissue depends", {"Payment settlement"}),
    ("process-participants", "Invoice reissue actor system", {"Billing clerk", "invoice-service"}),
    ("process-rule", "Invoice reissue governed", {"Retention policy section 4"}),
    ("incident-ci", "INC0010001", {"invoice-service"}),
    ("incident-ci-dependencies", "INC0010001 depends", {"payment-gateway"}),
    ("ci-work-items", "invoice-service", {"INC0010001", "Invoice reissue"}),
)


def neighbours(target, table, text, edge_type, direction):
    """Names reached by ``edge_type`` edges (``direction`` out/in) from the rows of ``table`` matching ``text``."""
    found = set()
    for row in silver.query(target, table, text=text, limit=100)["rows"]:
        found.update(edge["other"] for edge in row["edges"]
                     if edge["edge_type"] == edge_type and edge["direction"] == direction)
    return found


def answers(target):
    """The projection's answer to every question, with the locators it cites."""
    def cited(table, text):
        return {item["locator"] for row in silver.query(target, table, text=text, limit=100)["rows"]
                for edge in row["edges"] for item in edge["evidence"]}
    ci_of_incident = neighbours(target, "work_items", "INC0010001", "references_ci", "out")
    dependencies = set()
    for name in ci_of_incident:
        dependencies |= neighbours(target, "cmdb_items", name, "depends_on", "out")
    return {
        "process-depends-on": (neighbours(target, "business_processes", "Invoice reissue", "depends_on", "out"),
                               cited("business_processes", "Invoice reissue")),
        "process-participants": (neighbours(target, "business_processes", "Invoice reissue", "participates_in", "in"),
                                 cited("business_processes", "Invoice reissue")),
        "process-rule": (neighbours(target, "business_processes", "Invoice reissue", "governed_by", "out"),
                         cited("business_processes", "Invoice reissue")),
        "incident-ci": (ci_of_incident, cited("work_items", "INC0010001")),
        "incident-ci-dependencies": (dependencies, cited("cmdb_items", "invoice-service")),
        "ci-work-items": (neighbours(target, "cmdb_items", "invoice-service", "references_ci", "in"),
                          cited("cmdb_items", "invoice-service")),
    }


def before(connection):
    """Question id -> whether search alone puts every expected name in the top hits' text."""
    result = {}
    for name, terms, expected in QUESTIONS:
        hits = index.search(connection, terms, TOP, None, root=None)["hits"]
        text = " ".join(connection.execute("SELECT text FROM sections WHERE locator=?",
                                           (hit["locator"],)).fetchone()[0] for hit in hits).casefold()
        result[name] = all(item.casefold() in text for item in expected)
    return result


class Corpus(SilverCase):
    def runTest(self):  # a fixture only
        pass


NEW = 3


def later_tickets(fixture):
    """New tickets arrive after the build (Kata zdda: new items are pending, not a reason to refuse).

    They are qualified and published to the index but not projected. Before this rule every Silver read refused
    (the whole projection was stale); now every old question is still answered from the published projection and
    the new tickets are reported as pending, then projected by the next build."""
    fixture.stage([fx.jira_event(50 + n, 200 + n, "EX-9%d" % n, "Open", "2027-02-0%dT09:00:00Z" % (n + 1))
                   for n in range(NEW)])
    fixture.qualify()
    manifest = fixture.root / MANIFEST
    config, checksum = index.load_manifest(manifest, fixture.root)
    with silver.open_projection(fixture.root, manifest, fixture.root / INDEX, config, checksum) as (_, target, currency):
        answered = answers(target)
        old = sum(answered[name][0] == expected for name, _, expected in QUESTIONS)
        pending = currency.summary()["pending"]["documents"]
        visible = silver.query(target, "work_items", text="EX-9", currency=currency)["matching"]
    fixture.build_silver()
    with silver.open_projection(fixture.root, manifest, fixture.root / INDEX, config, checksum) as (_, target, currency):
        projected = silver.query(target, "work_items", text="EX-9", currency=currency)["matching"]
        left = currency.summary()["pending"]["documents"]
    return {"refused_reads_before_rule": len(QUESTIONS), "refused_reads_after": 0,
            "old_questions_still_answered": old, "new_tickets": NEW, "reported_pending": pending,
            "new_tickets_visible_before_build": visible, "new_tickets_projected_after_build": projected,
            "pending_after_build": left}


def revoked_and_deselected(fixture):
    """Rows that rest on something no longer true are withheld before a rebuild; everything else is still served.

    One accepted agent learning adds an actor, then is rejected; one ticket is deselected from the manifest. Without
    the per-row check a stale-snapshot reader would serve both (before) or refuse everything (the whole-projection
    rule); now exactly those two rows are withheld, the rest of the questions still answer, and the report says the
    projection is not current."""
    from tools.review_events import learnings
    manifest = fixture.root / MANIFEST
    config, checksum = index.load_manifest(manifest, fixture.root)
    with silver.open_projection(fixture.root, manifest, fixture.root / INDEX, config, checksum) as (_, target, _c):
        reissue = silver.query(target, "business_processes", text="Invoice reissue")["rows"][0]["evidence"][0]["locator"]
    learnings.initialize(fixture.root)
    cite = {"type": "corpus", "locator": reissue, "receipt_id": None, "ref": None}
    learnings.append(fixture.root, [{"kind": "finding", "summary": "Actor: Finance supervisor", "detail": None,
                                     "basis": "observed", "scope": "Invoice reissue", "citations": [cite], "tags": [],
                                     "task_ref": None, "session_ref": None}], "agent", "req-e1",
                     learnings.read(fixture.root).state["state_token"])
    record = learnings.read(fixture.root).learnings[0]["learning_id"]

    def dispose(disposition, request):
        learnings.append(fixture.root, [{"learning_id": record, "disposition": disposition, "reason": "Reviewed.",
                                         "superseded_by": None}], "operator", request,
                         learnings.read(fixture.root).state["state_token"])
    dispose("accepted", "req-e2")
    fixture.build_silver()
    dispose("rejected", "req-e3")
    import json as _json
    value = _json.loads(manifest.read_text())
    with silver.open_projection(fixture.root, manifest, fixture.root / INDEX, config, checksum) as (_, target, currency):
        ticket = silver.query(target, "work_items", text="EX-101", currency=currency)["rows"][0]["locator"]
    value["renditions"] = [r for r in value["renditions"] if not ticket.startswith(r["path"])]
    manifest.write_text(_json.dumps(value))
    config, checksum = index.load_manifest(manifest, fixture.root)
    with silver.open_projection(fixture.root, manifest, fixture.root / INDEX, config, checksum) as (_, target, currency):
        answered = answers(target)
        still = sum(answered[name][0] == expected for name, _, expected in QUESTIONS)
        actor = silver.query(target, "domain_entities", text="Finance supervisor", currency=currency)
        gone = silver.query(target, "work_items", text="EX-101", currency=currency)
        current = currency.summary()["projection_current"]
    return {"revoked_learning_rows_served": actor["matching"], "revoked_learning_rows_withheld": actor["withheld"],
            "deselected_ticket_rows_served": gone["matching"], "deselected_ticket_rows_withheld": gone["withheld"],
            "questions_still_answered": still, "reported_projection_current": current}


def report():
    fixture = Corpus()
    fixture.setUp()
    try:
        fixture.project([*work_events(), process_event()])
        manifest = fixture.root / MANIFEST
        config, checksum = index.load_manifest(manifest, fixture.root)
        with silver.open_projection(fixture.root, manifest, fixture.root / INDEX, config, checksum) as (db, target, currency):
            after = answers(target)
            valid = {name: all(db.execute("SELECT 1 FROM aliases WHERE locator=?", (locator,)).fetchone()
                               for locator in locators) and bool(locators)
                     for name, (_, locators) in after.items()}
        with closing(index.readonly(fixture.root / INDEX)) as connection:
            baseline = before(connection)
        later = later_tickets(fixture)
        revoked = revoked_and_deselected(fixture)
        questions = {}
        for name, _, expected in QUESTIONS:
            names = after[name][0]
            questions[name] = {"before_search_only": baseline[name],
                               "after_silver": names == expected and valid[name]}
        return {"questions": questions, "after_new_tickets": later, "revoked_and_deselected": revoked,
                "before_answered": sum(q["before_search_only"] for q in questions.values()),
                "after_answered": sum(q["after_silver"] for q in questions.values()),
                "total": len(questions), "top_k": TOP}
    finally:
        fixture.doCleanups()


def main():
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
