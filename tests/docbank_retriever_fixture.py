"""A synthetic instance whose selected documents are retained, read and bound in a scratch docbank daemon (Kata ghvn).

``Instance`` builds an instance with a catalog and ledger, submits Markdown originals, binds each to docbank,
selects the local rendition of each, builds the index, has docbank read each version and publishes the fence
snapshot. ``add`` and ``revise`` model new and re-collected documents; ``publish`` models auto-publication.
Every byte is synthetic."""
import hashlib
import json

from tests import docbank_daemon
from tests.support import WorkspaceCase
from tools.catalog import catalog_store as catalog
from tools.extraction import extract
from tools.intake import store as ledger, upload
from tools.review_events import corrections, event_store as events
from tools.substrate import registry

JSON = {"Content-Type": "application/json"}
PROFILE = docbank_daemon.RENDITION_PROFILE


_UPSTREAM = [0]  # one daemon serves many instances: every upstream item gets its own key


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class Instance(WorkspaceCase):
    def runTest(self):
        pass

    def start(self, daemon, documents):
        """``documents``: ``{name: markdown}``. Retain, bind, select, build and publish them all."""
        self.daemon = daemon
        ledger.initialize(self.root)
        catalog.initialize(self.root)
        self.outside = self.root / "outside-inbox"
        self.outside.mkdir()
        self.store = registry.document_store("docbank", root=self.root, url=daemon.url, api_key=daemon.key)
        self.client = self.store.client
        self.docs()
        events.initialize(self.root)  # before the build: the store's identity is part of the index
        corrections.initialize(self.root)
        self.config["renditions"] = []
        self.numbers, self.versions, self.paths, self.raw = 0, {}, {}, {}
        self.sids, self.upstream, self.history, self.retired = {}, {}, {}, set()
        self.by_version = {}
        self.consent = False
        for name, text in documents.items():
            self.add(name, text)
        self.reindex()
        return self

    def state(self):
        return catalog.status(self.root)

    def add(self, name, text, *, previous=None, bind=True, select=True):
        """Submit, bind and select one original (not yet published: it stays pending). ``previous`` names the
        document this one corrects: the same docbank node gains a version. ``bind=False`` retains it in docbank
        without binding the catalog artifact; ``select=False`` leaves it unqualified (never selected)."""
        self.numbers += 1
        sid = f"doc-{self.numbers}"
        path = self.outside / (sid + ".md")
        raw = text.encode()
        path.write_bytes(raw)
        value = upload.descriptor(submission_id=sid, format_name="text", name=name, actor="test-runner",
                                  reason="Docbank retriever test", correction_of=self.sids.get(previous))
        ids = upload.submit(self.root, path, value)["records"]
        if (previous or name) not in self.upstream:
            _UPSTREAM[0] += 1
            self.upstream[previous or name] = f"{_UPSTREAM[0]:024x}"
        upstream = self.upstream[previous or name]
        provenance = {"upstream_key": upstream, "name": name}
        if bind:
            provenance["artifact_id"] = ids["artifact_id"]
        else:
            provenance.update(receipt_id=ids["receipt_id"])
        if previous is not None:
            provenance["supersedes"] = self.versions[previous].version_id
        version = self.store.put(raw, expected_sha256=sha(raw), provenance=provenance)
        self.sids[name] = sid
        if not select:
            self.read(name, version)
            return ids, version
        prepared = extract.run(self.root, "prepare", ids["receipt_id"], "text")
        extract.run(self.root, "verify", ids["receipt_id"], "text")
        extract.run(self.root, "register", ids["receipt_id"], "text", "test-runner", self.state()["state_token"])
        child = next(r for r in catalog.read_records(self.root, receipt=ids["receipt_id"])["records"]
                     if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        child["data"]["coverage"] = "indexed"
        catalog.submit(self.root, [child], actor="test-runner", request_id="select-" + sid,
                       expected_state=self.state()["state_token"], reason="Select synthetic rendition")
        self.config["renditions"].append({"path": prepared["rendition"], "sha256": prepared["rendition_sha256"],
                                          "receipt_id": ids["receipt_id"], "format": "text",
                                          "context": ["documents/AGENTS.md"]})
        self.save_config()
        if previous is not None:
            self.retired.add(self.history[previous][-1].version_id)
        self.by_version[version.version_id] = self.config["renditions"][-1]
        self.history.setdefault(name, []).append(version)
        self.versions[name], self.paths[name], self.raw[name] = version, prepared["rendition"], raw
        self.read(name, version)
        return ids, version

    def read(self, name, version):
        """Have docbank read ``version``, except the HTML a daemon profile cannot read: the Librarian serves it."""
        if not name.lower().endswith((".html", ".htm")):
            self.process(version)

    def revise(self, name, text):
        """A new version of ``name``: same docbank node, a new receipt that corrects the previous one."""
        return self.add(name, text, previous=name)

    def process(self, version):
        selector = {"node_id": int(version.document_id), "content_version_id": version.version_id, "profile": PROFILE}
        plan = self.client.call("POST", "/api/v1/processing/plans", headers=JSON,
                                body=json.dumps({"selector": selector}).encode()).json()
        if not self.consent:
            self.client.call("POST", "/api/v1/processing/consent/grants", headers=JSON, body=json.dumps({
                "selector": selector, "plan_fingerprint": plan["fingerprint"]}).encode())
            self.consent = True
        self.client.call("POST", "/api/v1/processing/jobs", headers=JSON, body=json.dumps({
            "selector": selector, "plan_fingerprint": plan["fingerprint"], "consent": False}).encode())

    def reindex(self):
        """Publish the index and the fence snapshot (what auto-publication does); a corrected revision's
        predecessor is retired from the selection first."""
        gone = {self.by_version[v]["path"] for v in self.retired}
        self.config["renditions"] = [r for r in self.config["renditions"] if r["path"] not in gone]
        self.retired = set()
        self.build()
        try:
            from tools.substrate import docbank_snapshot  # absent on the commit before the docbank Retriever
        except ImportError:
            return None
        return docbank_snapshot.publish(self.root, self.db, self.client, PROFILE)

    def retriever(self, **options):
        from tools.context_index import context_index as index, snapshot as published
        manifest, config, checksum, db = published.resolve(self.root, self.manifest, self.db)
        connection = index.readonly(db)
        self.addCleanup(connection.close)
        reader = published.Reader(self.root, manifest, db, config, checksum, connection=connection)
        state = reader.begin()
        return registry.retriever("docbank", connection=connection, root=self.root, config=state.config, db=db,
                                  state=state, url=self.daemon.url, api_key=self.daemon.key, profile=PROFILE,
                                  **options)
