"""Before/after eval for Markdown preamble indexing (Kata a2kx): synthetic paged, headingless, empty and
multi-heading documents, read through ``search``, ``get`` and citation resolution, reduced to body-free facts.

``python -m tests.preamble_eval`` prints the report. It uses only public entry points (``index.search``,
``packets.packet``, ``resolution.resolve``), so it runs unchanged on the commit before preamble indexing and
on the one after. ``tests/preamble_eval_before.json`` is that run on the parent commit; the test compares the
current report with ``tests/preamble_eval_after.json`` and checks the heading targets did not move. The text
is synthetic (the shared golden renditions plus the documents below); no instance data is read.
"""
from contextlib import closing
import hashlib
import json
import sys

from tests import docbank_anchor_fixture as fixture
from tests.support import WorkspaceCase
from tools.context_index import context_index as index, packets, resolution

MULTI = ("Overview line one about quarterly zebra planning.\nOverview line two continues the planning.\n\n"
         "# Guide\n\nGuide body about planning.\n\n## Notes\n\nFirst notes.\n\n## Notes\n\nSecond notes.\n")
BLANK_ONLY = "\n  \n\n"
HEADED = "# Only Headings\n\nNo text comes first here, only a zebra heading body.\n"
DOCUMENTS = {
    "paged.md": dict((name, text) for name, text, _ in fixture.cases())["paged-preamble"],
    "paged-headingless.md": dict((name, text) for name, text, _ in fixture.cases())["paged-headingless"],
    "headingless.md": dict((name, text) for name, text, _ in fixture.cases())["headingless"],
    "multi.md": MULTI,
    "headed.md": HEADED,
    "empty.md": "",
    "blank.md": BLANK_ONLY,
}
# (document, anchor): every citation the eval resolves and gets, including preamble anchors that did not exist
CITATIONS = (
    ("paged.md", "page-1"), ("paged.md", "page-2"), ("paged.md", "chapter"), ("paged.md", ""),
    ("paged-headingless.md", "page-1"), ("paged-headingless.md", "page-3"), ("paged-headingless.md", "line-1"),
    ("headingless.md", "line-1"), ("headingless.md", "line-2"), ("headingless.md", "line-3"),
    ("multi.md", "line-1"), ("multi.md", "line-2"), ("multi.md", "line-3"), ("multi.md", "guide"),
    ("multi.md", "guide/notes"), ("multi.md", "guide/notes-2"), ("multi.md", ""),
    ("headed.md", "only-headings"), ("headed.md", "line-1"),
    ("empty.md", "line-1"), ("empty.md", "page-1"), ("empty.md", ""),
    ("blank.md", "line-2"),
)
SEARCHES = (
    ("cover-page", "cover page heading", None), ("headingless-line", "headings", None),
    ("headingless-two-lines", "headings lines", None), ("multi-preamble", "zebra planning", None),
    ("multi-heading", "planning guide", None), ("zebra-everywhere", "zebra", None),
    ("page-two", "second page plain", None), ("scoped", "planning", "documents/multi.md"),
    ("absent", "zzqqxx", None),
)


class Corpus(WorkspaceCase):
    def runTest(self):  # a WorkspaceCase is only a fixture here
        pass

    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        for name, text in DOCUMENTS.items():
            (self.root / "documents" / name).write_text(text)
        self.config["documents"] = [{"path": f"documents/{name}", "role": "toolkit-documentation", "context": []}
                                    for name in DOCUMENTS]
        self.build()


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _resolved(connection, locator, root):
    found = resolution.resolve(connection, locator, root=root)
    return {key: found.get(key) for key in ("status", "tier", "resolved_locator", "content_sha256")}


def _read(connection, config, locator, root):
    try:
        packet = packets.packet(connection, config, locator, 30000, root=root)
    except index.IndexError_ as error:
        return {"refused": str(error).split(";")[0]}
    return {"pieces": [{"reasons": piece["reasons"], "lines": [piece["line_start"], piece["line_end"]],
                        "text_sha256": _digest(piece["text"])} for piece in packet["pieces"]]}


def report():
    """A body-free report: per citation its resolution and the pieces ``get`` returns; per search the ranked
    locators with line spans; and the section count of the index."""
    fixture_case = Corpus()
    fixture_case.setUp()
    try:
        config = index.load_manifest(fixture_case.manifest, fixture_case.root)[0]
        with closing(index.readonly(fixture_case.db)) as connection:
            citations = {}
            for name, anchor in CITATIONS:
                locator = f"documents/{name}" + ("#" + anchor if anchor else "")
                citations[locator] = {"resolve": _resolved(connection, locator, fixture_case.root),
                                      "get": _read(connection, config, locator, fixture_case.root)}
            searches = {}
            for name, query, path in SEARCHES:
                found = index.search(connection, query, 20, path, root=fixture_case.root)
                searches[name] = [[hit["locator"], hit["line_start"], hit["line_end"]] for hit in found["hits"]]
            return {"citations": citations, "searches": searches,
                    "sections": index.count_index(connection)["sections"]}
    finally:
        fixture_case.doCleanups()


def main():
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
