"""Routing of formats a docbank daemon cannot read to the local index, and the rank fusion of both lists (Kata 3yvr).

Pure functions over synthetic coverage rows; no daemon. The daemon-backed behavior is in
``tests.test_substrate_docbank_retriever``."""
import unittest

from tools.substrate import docbank_routing as routing
from tools.substrate.values import SearchHit


def row(identifier, extensions, state, media_type="application/octet-stream"):
    return {"id": identifier, "extensions": extensions, "media_type": media_type,
            "capabilities": {"text": {"state": state}}}


COVERAGE = {"contract_version": "format-coverage/v1", "formats": [
    row("docx", ["docx"], "qualified"), row("odt", ["odt"], "unsupported"), row("csv", ["csv"], "unqualified"),
    row("html", ["html", "htm"], "unsupported"), row("png", ["png"], "unsupported"),
    row("txt", ["txt", "text"], "unsupported", "text/plain"),
    row("markdown", ["md", "markdown"], "unsupported", "text/markdown")]}


class Routing(unittest.TestCase):
    def test_images_html_and_formats_the_daemon_does_not_qualify_are_local_and_the_rest_docbank(self):
        wanted = {"scan.png": ("local", "image"), "photo.JPEG": ("local", "image"), "page.html": ("local", "html"),
                  "page.htm": ("local", "html"), "letter.odt": ("local", "odt"), "table.csv": ("local", "csv"),
                  "memo.docx": ("docbank", None), "notes.md": ("docbank", None), "notes.txt": ("docbank", None),
                  "noextension": ("local", "unknown"), "thing.zzz": ("local", "unknown")}
        index = routing.coverage_index(COVERAGE)
        self.assertEqual({name: routing.route(name, index) for name in wanted}, wanted)

    def test_images_and_html_are_local_without_any_coverage(self):
        self.assertEqual(routing.route("scan.png", None), ("local", "image"))
        self.assertEqual(routing.route("memo.docx", None), ("docbank", None))

    def test_a_mime_archive_named_doc_stays_with_docbank_because_its_rendition_is_mhtml(self):
        index = routing.coverage_index({**COVERAGE, "formats": [*COVERAGE["formats"],
                                                                row("mhtml", ["mhtml"], "qualified"),
                                                                row("doc", ["doc"], "unsupported")]})
        self.assertEqual(routing.route("export.doc", index, "mhtml"), ("docbank", None))
        self.assertEqual(routing.route("export.doc", index), ("local", "doc"))


def hit(name, backend, rank, low=False):
    return SearchHit(locator=name, version_id=name, score=float(rank), lane="lexical", record={
        "confidence": {"level": "low" if low else "normal", "reasons": []}})


class Fusion(unittest.TestCase):
    def names(self, fused):
        return [item.locator for item in fused]

    def test_two_lists_interleave_by_rank_position_and_ties_go_to_docbank_first(self):
        docbank = [hit("d1", "docbank", 1), hit("d2", "docbank", 2), hit("d3", "docbank", 3)]
        local = [hit("l1", "local", 1), hit("l2", "local", 2)]
        self.assertEqual(self.names(routing.fuse([docbank, local], "include")), ["d1", "l1", "d2", "l2", "d3"])
        self.assertEqual(self.names(routing.fuse([docbank, local], "include")),
                         self.names(routing.fuse([docbank, local], "include")))

    def test_raw_scores_never_decide_the_order(self):
        docbank = [SearchHit("d1", "d1", 0.001, "lexical", record={"confidence": {"level": "normal"}})]
        local = [SearchHit("l1", "l1", -50.0, "lexical", record={"confidence": {"level": "normal"}})]
        self.assertEqual(self.names(routing.fuse([docbank, local], "include")), ["d1", "l1"])

    def test_last_keeps_every_low_confidence_hit_after_every_normal_one(self):
        docbank = [hit("d1", "docbank", 1, low=True), hit("d2", "docbank", 2)]
        local = [hit("l1", "local", 1), hit("l2", "local", 2, low=True)]
        self.assertEqual(self.names(routing.fuse([docbank, local], "last")), ["l1", "d2", "d1", "l2"])
        self.assertEqual(self.names(routing.fuse([docbank, local], "include")), ["d1", "l1", "d2", "l2"])


if __name__ == "__main__":
    unittest.main()
