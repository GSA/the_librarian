"""Which backend serves a selected document, and how two ranked lists become one (Kata 3yvr).

A docbank daemon's text profile reads some formats and not others: no profile reads ``text/html``, and images
need a service the daemon may not run. Those documents stay in the Librarian's own index (``local``); every other
selected document is fenced to docbank. The decision is made once, when the fence snapshot is published, from the
original's file name and the daemon's ``format-coverage/v1`` snapshot, so a search never asks docbank about a
document it cannot read.

Two ranked lists (docbank's and the local index's) are merged by rank position, not by raw score: a docbank
``lexical_score`` and an FTS5 ``bm25`` come from different indexes and cannot be compared. The merge is reciprocal
rank fusion with the usual constant, so it is stable and a hit that both lists rank well is not needed to win.
"""
import dataclasses

DOCBANK, LOCAL = "docbank", "local"
IMAGES = frozenset({"png", "jpg", "jpeg", "gif", "webp", "tif", "tiff", "bmp"})
WEB = frozenset({"html", "htm", "xhtml"})
# Media types docbank's plain-text reader serves although the daemon's coverage lists no qualification fixture for
# them yet (it reports ``unsupported``): these formats stay with docbank. Every other format whose text capability
# is not qualified is read locally.
PLAIN_TEXT = frozenset({
    "text/plain", "text/markdown", "text/x-rst", "application/x-tex", "application/json", "application/x-ndjson",
    "application/xml", "application/yaml", "text/csv", "text/javascript", "text/x-go", "text/x-python"})
K = 60  # reciprocal rank fusion constant


def coverage_index(coverage):
    """``{extension: (catalog id, media type, text state)}`` of a ``format-coverage/v1`` snapshot."""
    found = {}
    for entry in coverage.get("formats", []):
        state = entry["capabilities"]["text"]["state"]
        for extension in entry.get("extensions", []):
            found[extension] = (entry["id"], entry.get("media_type", ""), state)
    return found


def route(name, index, format=None):
    """``("docbank", None)`` or ``("local", label)`` for an original called ``name``. ``format`` is the Librarian's
    rendition format when it says more than the name does (a MIME archive saved as ``.doc`` is ``mhtml``).
    ``index`` is a ``coverage_index`` or None, in which case only images and HTML are local."""
    extension = str(name).rpartition(".")[2].lower() if "." in str(name) else ""
    if format == "mhtml":
        extension = "mhtml"
    if extension in IMAGES:
        return LOCAL, "image"
    if extension in WEB:
        return LOCAL, "html"
    if index is None:
        return DOCBANK, None
    found = index.get(extension)
    if found is None:
        return LOCAL, "unknown"
    identifier, media_type, state = found
    if state == "qualified" or media_type in PLAIN_TEXT:
        return DOCBANK, None
    return LOCAL, identifier


def fuse(lists, floor, k=K):
    """One ranked list from ranked ``lists`` (docbank's first): each hit scores ``1 / (k + rank)`` in its own list,
    equal scores keep the earlier list first, and in ``last`` mode every low-confidence hit follows every normal one.
    The returned hits carry the fused score; their raw scores stay in their records."""
    fused = []
    for number, hits in enumerate(lists):
        for rank, hit in enumerate(hits, 1):
            low = hit.record.get("confidence", {}).get("level") == "low"
            fused.append((floor == "last" and low, -1.0 / (k + rank), number, rank, hit))
    fused.sort(key=lambda item: item[:4])
    return [dataclasses.replace(hit, score=-score) for _, score, _, _, hit in fused]
