"""Before/after eval for the docbank parity gate (Kata 8v3h).

``python -m tests.parity_eval`` builds one synthetic instance (twelve two-section documents, one open claim
correction, one unreviewed new version, one pending addition) bound to a scratch API-only docbank daemon, takes a split
backup of it, and runs ``tools.substrate.parity`` over it: once on the healthy instance, then once per injected
fault. Per scenario it reports the decision, the failing checks and the key counts. The faults replace one
backend's behavior behind its port: bytes the bank returns, a section a citation resolves to, a search that finds
nothing, a hit from an unselected document and an extraction of other text or other confidence reasons. The daemon
build used here does not qualify the ``text`` format, so the real extractor pair holds ``flip-except:extractor``;
stand-in extractors that claim it show the gate flipping and failing on its own check.

Before (the PR base commit): there is no gate, so every scenario would have flipped. After: the healthy instance
is ``flip`` (or ``flip-except:extractor`` when the daemon build does not qualify every format the local extractor
runs), and each fault holds the flip on its own check. Every document is synthetic text written here; no instance
data is read.
"""
import json
from pathlib import Path
import sys
import tempfile

from tests import docbank_daemon, docbank_retriever_eval as base
from tools.context_index import context_index as index, snapshot as published
from tools.substrate import parity, registry
from tools.substrate.values import Detection, Rendition


class Retrieve:
    """A retriever whose behavior a fault changes; everything else is the wrapped backend's."""

    def __init__(self, inner, *, search=None, resolve=None):
        self.inner, self._search, self._resolve = inner, search, resolve

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def search(self, query, *, limit, filters=None):
        found = self.inner.search(query, limit=limit, filters=filters)
        return self._search(found) if self._search else found

    def resolve(self, locator, **options):
        found = self.inner.resolve(locator, **options)
        return self._resolve(found) if self._resolve else found


class Bank:
    """A document store that hands back other bytes than the catalog pins."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def read(self, version_id):
        return b"altered " + self.inner.read(version_id)


class Reader:
    """A stand-in extractor that claims ``text`` (the daemon build used here does not qualify it) and reads each
    document as its own bytes, with the ``words`` and ``reasons`` a fault changes."""

    def __init__(self, name, *, words="", reasons=()):
        self.name, self.words, self.reasons = name, words, tuple(reasons)

    def capabilities(self):
        return {"text": frozenset({"retain", "text"})}

    def available(self, format):
        return None

    def detect(self, content, *, name):
        return Detection("text")

    def published(self, version, content, *, format, name=""):
        return self.extract(version, content, format=format, name=name)

    def extract(self, version, content, *, format, name=""):
        return Rendition(version.version_id, format, self.name, version.sha256, self.reasons,
                         {"text": self.words + content.decode()})

    def text(self, rendition):
        return rendition.payload["text"]


def cases(fixture):
    found = [{"id": f"known-{number:02d}", "origin": "authored", "query": query, "k": 10,
              "expect_paths": [fixture.paths[name]]} for number, (query, name, _) in enumerate(base.queries())]
    found += [{"id": f"absent-{number}", "origin": "authored", "query": query, "k": 10, "expect_absent": True,
               "expect_absence": "absent-corpus"} for number, query in enumerate(base.ABSENT)]
    return found


def context(fixture, daemon):
    manifest, config, checksum, db = published.resolve(fixture.root, fixture.manifest, fixture.db)
    connection = index.readonly(db)
    fixture.addCleanup(connection.close)
    reader = published.Reader(fixture.root, manifest, db, config, checksum, connection=connection)
    state = reader.begin()
    return parity.Context(
        fixture.root, connection, state, db,
        registry.retriever("local", connection=connection, root=fixture.root, config=state.config),
        fixture.retriever(), fixture.store,
        (registry.extractor("local", root=fixture.root),
         registry.extractor("docbank", root=fixture.root, url=daemon.url, api_key=daemon.key,
                            profile=docbank_daemon.RENDITION_PROFILE)))


def faults(ctx):
    """``{name: Context}`` of the same instance with one backend fault injected."""
    def with_(**changes):
        values = dict(root=ctx.root, connection=ctx.connection, state=ctx.state, db=ctx.db, local=ctx.local,
                      docbank=ctx.docbank, store=ctx.store, extractors=ctx.extractors)
        return parity.Context(**{**values, **changes})

    def elsewhere(found):  # the section a citation resolves to is another one
        return {**found, "resolved_anchor": "other-section", "resolved_locator": found["resolved_locator"].partition("#")[0]
                + "#other-section", "content_sha256": "0" * 64} if found["status"] == "resolved" else found

    def nothing(found):
        return type(found)(hits=(), lane=found.lane, mode=found.mode, confidence=found.confidence)

    def stranger(found):  # a hit from a document that is not selected
        from dataclasses import replace
        hits = tuple(replace(hit, record={**hit.record, "path": "documents/unselected.md"}) for hit in found.hits)
        return type(found)(hits=hits, lane=found.lane, mode=found.mode, confidence=found.confidence)

    return {"altered-bank-bytes": with_(store=Bank(ctx.store)),
            "citation-resolves-elsewhere": with_(docbank=Retrieve(ctx.docbank, resolve=elsewhere)),
            "search-finds-nothing": with_(docbank=Retrieve(ctx.docbank, search=nothing)),
            "hit-from-unselected-document": with_(docbank=Retrieve(ctx.docbank, search=stranger)),
            "qualified-extractor": with_(extractors=(Reader("local"), Reader("docbank"))),
            "other-extracted-text": with_(extractors=(Reader("local"), Reader("docbank", words="different "))),
            "other-confidence-reasons": with_(extractors=(Reader("local"), Reader("docbank", reasons=("machine-ocr",))))}


def summary(report):
    checks = report["checks"]
    return {"decision": report["decision"], "failing": report["failing"],
            "identity": {k: checks["identity"][k] for k in ("qualified_versions", "bound", "hash_mismatches")},
            "anchors": {k: checks["anchors"].get(k) for k in ("citations", "same_text", "wrong_binds")},
            "corrections": {k: checks["corrections"].get(k)
                            for k in ("active_corrections", "locator_missing_after_flip")},
            "retrieval": {name: {k: checks["retrieval"][name][k] for k in ("mrr", "recall_at_k", "absence_accuracy",
                                                                           "leakage", "below_floor")}
                          for name in ("local", "docbank")}}


def report():
    if docbank_daemon.binary() is None:
        return {"after": {"available": False, "reason": docbank_daemon.SKIP},
                "before": {"gate": "absent: every scenario would have flipped"}}
    daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG)
    scratch = Path(tempfile.mkdtemp(prefix="librarian-parity-"))
    fixture = base.build(daemon)
    try:
        prefix = scratch / "out" / "split"
        prefix.parent.mkdir()
        options = {"url": daemon.url, "api_key": daemon.key, "repo": str(scratch / "repo")}
        registry.backup("docbank", root=fixture.root, **options).create(fixture.root, prefix)
        ctx = context(fixture, daemon)
        run = lambda c: summary(parity.run(c, cases(fixture), backup_prefix=prefix, backup_options=options, sample=6))
        result = {"healthy": run(ctx), **{name: run(broken) for name, broken in faults(ctx).items()}}
        return {"before": {"gate": "absent: every scenario would have flipped"}, "after": result}
    finally:
        daemon.stop()
        fixture.doCleanups()
        import shutil
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
