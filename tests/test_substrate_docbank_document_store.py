"""The ``docbank`` DocumentStore backend against a scratch API-only daemon (Kata 34vb).

Skipped with a clear reason when no docbank binary is available (``DOCBANK_BIN`` or PATH). Every byte is
synthetic. The shared contract runs unchanged; the specifics cover the HTTP wire, nodes, provenance and the
identity map."""
import hashlib
import json
import threading
from pathlib import Path
import tempfile
import unittest

from tests import docbank_daemon
from tests.substrate_contract import DocumentStoreContract
from tools.catalog import catalog_store as catalog
from tools.context_index import integrity
from tools.intake import store as ledger, upload
from tools.substrate import docbank_client, identity_map, registry
from tools.substrate.docbank_document_store import COLLECTOR_KIND, DocbankDocumentStore, LIBRARIAN_KIND, _multipart, node_dir
from tools.substrate.errors import DocumentStoreFailure
from tools.substrate.ports import DocumentStore

ONE, TWO = b"synthetic doc one\n", b"synthetic doc two\n"
UPSTREAM, OTHER_UPSTREAM = "0f" * 12, "1e" * 12
COLLECTOR_RECEIPT = "rcpt-" + "ab12" * 6


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class DaemonCase(unittest.TestCase):
    def daemon(self, **options):
        daemon = docbank_daemon.Daemon(**options)
        self.addCleanup(daemon.stop)
        return daemon

    def connect(self, daemon, **options):
        return registry.document_store("docbank", url=daemon.url, api_key=daemon.key, **options)


class DocbankContract(DocumentStoreContract, DaemonCase):
    cross_document_supersession = True

    def make_backend(self):
        self.daemons = getattr(self, "daemons", [])
        daemon = self.daemon()
        self.daemons.append(daemon)
        return self.connect(daemon)

    def provenance(self, key, supersedes=None):
        value = {"origin_key": "receipt:" + key, "name": key + ".txt"}
        if supersedes is not None:
            value["supersedes"] = supersedes
        return value

    def tamper(self, version):
        self.daemons[0].blob(version.sha256).write_bytes(b"synthetic damaged bytes\n")


class DocbankSpecifics(DaemonCase):
    def setUp(self):
        self.daemon_ = self.daemon()
        self.store = self.connect(self.daemon_)

    def put(self, key, content, **extra):
        return self.store.put(content, expected_sha256=sha(content), provenance={"origin_key": key, **extra})

    def test_it_satisfies_the_port_and_is_registered(self):
        self.assertIsInstance(self.store, DocumentStore)
        self.assertEqual(self.store.name, "docbank")

    def test_a_daemon_that_is_not_api_only_is_refused(self):
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.connect(self.daemon(api_only=False))
        self.assertEqual(raised.exception.code, "intake-not-api-only")

    def test_a_wrong_key_and_an_unreachable_daemon_fail_with_codes(self):
        with self.assertRaises(DocumentStoreFailure) as raised:
            registry.document_store("docbank", url=self.daemon_.url, api_key="wrong-key")
        self.assertEqual(raised.exception.code, "backend-refused")
        self.assertNotIn("wrong-key", str(raised.exception))
        self.daemon_.stop()
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.put("receipt:D1", ONE)
        self.assertEqual(raised.exception.code, "backend-unavailable")

    def test_one_node_per_origin_with_a_new_version_for_each_re_collected_change(self):
        first = self.put("collector:" + UPSTREAM, ONE, collector_receipt_id=COLLECTOR_RECEIPT, name="a.txt")
        second = self.put("collector:" + UPSTREAM, TWO, collector_receipt_id="rcpt-" + "cd34" * 6, name="a.txt")
        self.assertEqual(second.document_id, first.document_id)
        chain = self.store.versions(first.document_id)
        self.assertEqual([v.version_id for v in chain], [first.version_id, second.version_id])
        self.assertEqual(chain[0].superseded_by, second.version_id)
        self.assertEqual(self.store.read(first.version_id), ONE)
        self.assertEqual(self.store.read(second.version_id), TWO)

    def test_identical_bytes_from_two_origins_are_two_nodes_that_each_keep_their_receipt(self):
        a = self.put("collector:" + UPSTREAM, ONE, collector_receipt_id=COLLECTOR_RECEIPT)
        b = self.put("collector:" + OTHER_UPSTREAM, ONE, collector_receipt_id="rcpt-" + "cd34" * 6)
        self.assertNotEqual((a.document_id, a.version_id), (b.document_id, b.version_id))
        self.assertEqual(a.sha256, b.sha256)
        [found] = self.store.receipt_versions(COLLECTOR_KIND, COLLECTOR_RECEIPT)
        self.assertEqual((str(found["node_id"]), found["content_version_id"], found["blob_hash"]),
                         (a.document_id, a.version_id, sha(ONE)))

    def test_the_provenance_fact_is_written_with_the_version_and_records_the_origin(self):
        version = self.put("receipt:D1", ONE, origin_locator="origin://example/a", receipt_id="D1")
        [found] = self.store.receipt_versions(LIBRARIAN_KIND, "D1")
        self.assertEqual((found["content_version_id"], found["original_path"]), (version.version_id, "origin://example/a"))

    def test_a_reingest_of_the_same_bytes_converges_without_a_new_version(self):
        first = self.put("receipt:D1", ONE)
        self.assertEqual(self.put("receipt:D1", ONE), first)
        self.assertEqual(len(self.store.versions(first.document_id)), 1)

    def test_the_same_bytes_under_a_new_receipt_are_their_own_version_and_a_retry_converges(self):
        first = self.put("collector:" + UPSTREAM, ONE, collector_receipt_id=COLLECTOR_RECEIPT)
        again = self.put("collector:" + UPSTREAM, ONE, collector_receipt_id="rcpt-" + "cd34" * 6)
        self.assertEqual(again.document_id, first.document_id)
        self.assertNotEqual(again.version_id, first.version_id)
        self.assertEqual(self.put("collector:" + UPSTREAM, ONE, collector_receipt_id="rcpt-" + "cd34" * 6), again)
        self.assertEqual(len(self.store.versions(first.document_id)), 2)

    def test_a_second_successor_of_one_version_is_refused_and_a_retry_of_the_first_is_not(self):
        first = self.put("receipt:D1", ONE)
        second = self.put("receipt:D1", TWO, supersedes=first.version_id)
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.put("receipt:D1", b"synthetic doc three\n", supersedes=first.version_id)
        self.assertEqual(raised.exception.code, "supersession-refused")
        self.assertEqual(self.put("receipt:D1", TWO, supersedes=first.version_id), second)
        self.assertEqual(len(self.store.versions(first.document_id)), 2)

    def test_a_replacement_names_the_exact_version_and_keeps_it_when_the_other_document_grows(self):
        old = self.put("receipt:D1", ONE)
        first = self.put("receipt:D2", TWO)
        self.assertEqual(self.store.mark_superseded(old.version_id, first.version_id).superseded_by, first.version_id)
        head = self.put("receipt:D2", b"synthetic doc three\n")  # the successor document gains a version
        self.assertEqual(self.store.get_version(old.version_id).superseded_by, first.version_id)
        self.assertEqual(self.store.mark_superseded(old.version_id, first.version_id).superseded_by, first.version_id)
        with self.assertRaises(DocumentStoreFailure) as raised:  # another version of that document is another link
            self.store.mark_superseded(old.version_id, head.version_id)
        self.assertEqual(raised.exception.code, "supersession-refused")
        self.assertEqual(self.store.get_version(old.version_id).superseded_by, first.version_id)

    def test_an_explicit_supersedes_cannot_return_itself_or_an_ancestor(self):
        first = self.put("receipt:D1", ONE)
        with self.assertRaises(DocumentStoreFailure) as raised:  # the same receipt and bytes as the version itself
            self.put("receipt:D1", ONE, supersedes=first.version_id)
        self.assertEqual(raised.exception.code, "supersession-refused")
        second = self.put("receipt:D1", TWO, supersedes=first.version_id)
        with self.assertRaises(DocumentStoreFailure):  # nor an ancestor as the successor of the newer version
            self.put("receipt:D1", ONE, supersedes=second.version_id)
        self.assertEqual(len(self.store.versions(first.document_id)), 2)

    def test_a_competing_successor_written_during_a_put_is_rechecked_not_appended(self):
        first = self.put("receipt:D1", ONE)
        rival = self.connect(self.daemon_)
        real, state = self.store.client.send, {"done": False}

        def racing(method, path, **options):
            if method == "PUT" and path.endswith("/content") and not state["done"]:
                state["done"] = True  # another writer adds the successor after this put read the node
                rival.put(b"synthetic rival\n", expected_sha256=sha(b"synthetic rival\n"),
                          provenance={"origin_key": "receipt:D1", "supersedes": first.version_id})
            return real(method, path, **options)
        self.store.client.send = racing
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.put("receipt:D1", TWO, supersedes=first.version_id)
        self.assertEqual(raised.exception.code, "supersession-refused")
        self.assertEqual([v.sha256 for v in self.store.versions(first.document_id)], [sha(ONE), sha(b"synthetic rival\n")])

    def test_the_audit_checks_older_versions_and_counts_a_bound_head_once(self):
        first = self.put("receipt:D1", ONE)
        self.put("receipt:D1", TWO)
        self.assertEqual(self.store.audit_integrity()["checked"], 2)
        self.daemon_.blob(first.sha256).write_bytes(b"synthetic damaged bytes\n")
        report = self.store.audit_integrity()
        self.assertEqual((report["clean"], report["mismatches"], report["checked"]), (False, 1, 2))
        self.assertIs(self.store.verify_integrity(first.version_id), False)

    def test_trashed_and_out_of_root_nodes_are_not_in_the_feed_or_the_candidates(self):
        kept = self.put("receipt:D1", ONE)
        gone = self.put("receipt:D2", TWO)
        elsewhere = self.connect(self.daemon_, vault_root="/other-root")
        outside = elsewhere.put(b"synthetic elsewhere\n", expected_sha256=sha(b"synthetic elsewhere\n"),
                                provenance={"origin_key": "receipt:D3"})
        node = self.store._node(int(gone.document_id))
        self.store.client.call("POST", f"/api/v1/nodes/{node['id']}/trash", headers={"If-Match": str(node["revision"])})
        self.assertEqual(self.store.changes(None).changes, (kept.version_id,))
        self.assertEqual(elsewhere.changes(None).changes, (outside.version_id,))
        with self.assertRaises(DocumentStoreFailure) as raised:  # a trashed node is not a place to append
            self.store.put(b"synthetic late\n", expected_sha256=sha(b"synthetic late\n"),
                           provenance={"origin_key": "receipt:D2", "supersedes": gone.version_id})
        self.assertEqual(raised.exception.code, "unknown-document")

    def test_retrying_an_older_receipt_after_a_newer_one_returns_its_version_and_changes_nothing(self):
        a = self.put("collector:" + UPSTREAM, ONE, collector_receipt_id=COLLECTOR_RECEIPT)
        b = self.put("collector:" + UPSTREAM, TWO, collector_receipt_id="rcpt-" + "cd34" * 6)
        again = self.put("collector:" + UPSTREAM, ONE, collector_receipt_id=COLLECTOR_RECEIPT)
        self.assertEqual((again.version_id, again.superseded_by), (a.version_id, b.version_id))
        self.assertEqual([v.version_id for v in self.store.versions(a.document_id)], [a.version_id, b.version_id])
        with self.assertRaises(DocumentStoreFailure) as raised:  # a receipt's bytes never change
            self.put("collector:" + UPSTREAM, b"synthetic doc three\n", collector_receipt_id=COLLECTOR_RECEIPT)
        self.assertEqual(raised.exception.code, "receipt-conflict")
        self.assertEqual(len(self.store.versions(a.document_id)), 2)

    def trash(self, version):
        node = self.store._node(int(version.document_id))
        self.store.client.call("POST", f"/api/v1/nodes/{node['id']}/trash", headers={"If-Match": str(node["revision"])})

    def test_a_trashed_document_is_unknown_to_every_port_method(self):
        kept, gone = self.put("receipt:D1", ONE), self.put("receipt:D2", TWO)
        self.trash(gone)
        for name, call, code in (("get_version", lambda: self.store.get_version(gone.version_id), "unknown-version"),
                                 ("read", lambda: self.store.read(gone.version_id), "unknown-version"),
                                 ("verify", lambda: self.store.verify_integrity(gone.version_id), "unknown-version"),
                                 ("versions", lambda: self.store.versions(gone.document_id), "unknown-document"),
                                 ("link as old", lambda: self.store.mark_superseded(gone.version_id, kept.version_id),
                                  "unknown-version"),
                                 ("link as new", lambda: self.store.mark_superseded(kept.version_id, gone.version_id),
                                  "unknown-version")):
            with self.subTest(method=name), self.assertRaises(DocumentStoreFailure) as raised:
                call()
            self.assertEqual(raised.exception.code, code)
        self.assertEqual(self.store.audit_integrity()["checked"], 1)

    def test_a_link_pins_both_versions_and_does_not_move_when_either_document_grows(self):
        a1, b1 = self.put("receipt:D1", ONE), self.put("receipt:D2", TWO)
        self.store.mark_superseded(a1.version_id, b1.version_id)
        a2 = self.put("receipt:D1", b"synthetic doc three\n")
        self.put("receipt:D2", b"synthetic doc four\n")
        chain = self.store.versions(a1.document_id)
        self.assertEqual([(v.version_id, v.superseded_by) for v in chain], [(a1.version_id, b1.version_id), (a2.version_id, None)])
        self.assertEqual(self.store.mark_superseded(a1.version_id, b1.version_id).superseded_by, b1.version_id)
        for old, new in ((a1, a2), (a2, b1), (a2, a1)):  # a competing link, or any second one, is refused
            with self.subTest(old=old.version_id[:4], new=new.version_id[:4]), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.mark_superseded(old.version_id, new.version_id)
            self.assertEqual(raised.exception.code, "supersession-refused")

    def test_a_link_decides_again_when_the_node_changes_under_it(self):
        a1, b1 = self.put("receipt:D1", ONE), self.put("receipt:D2", TWO)
        real, state = self.store.client.send, {"done": False}

        def racing(method, path, **options):
            if method == "PUT" and "/superseded-by/" in path and not state["done"]:
                state["done"] = True  # a version is appended to the old document after the revision was read
                self.put("receipt:D1", b"synthetic doc three\n")
            return real(method, path, **options)
        self.store.client.send = racing
        with self.assertRaises(DocumentStoreFailure) as raised:  # A1 is no longer the head: nothing is linked
            self.store.mark_superseded(a1.version_id, b1.version_id)
        self.assertEqual(raised.exception.code, "supersession-refused")
        self.assertEqual(self.store._successors(int(a1.document_id)), {})

    def directory_of(self, origin_key):
        return self.store.client.call("GET", "/api/v1/path", query={
            "path": node_dir(self.store.vault_root, origin_key)}).json()["id"]

    def race(self, key, puts):
        """Run ``puts`` ([(bytes, collector receipt)]) at once through separate clients; ``(versions, errors)``."""
        stores = [self.connect(self.daemon_) for _ in puts]
        results, errors, gate = [None] * len(puts), [], threading.Barrier(len(puts))

        def work(index, raw, receipt):
            try:
                gate.wait()
                results[index] = stores[index].put(raw, expected_sha256=sha(raw), provenance={
                    "origin_key": key, "collector_receipt_id": receipt})
            except Exception as error:  # noqa: BLE001 - returned for the assertion
                errors.append(error)
        threads = [threading.Thread(target=work, args=(i, raw, receipt)) for i, (raw, receipt) in enumerate(puts)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        return results, errors

    def test_concurrent_first_puts_of_one_origin_make_one_node_and_keep_distinct_receipts(self):
        for same_bytes, letter in ((True, "a"), (False, "b")):
            with self.subTest(same_bytes=same_bytes):
                key = "collector:" + letter * 24
                receipts = ["rcpt-" + letter * 24, "rcpt-" + ("c" if letter == "a" else "d") * 24]
                results, errors = self.race(key, [(ONE, receipts[0]), (ONE if same_bytes else TWO, receipts[1])])
                self.assertEqual(errors, [])
                self.assertEqual(results[0].document_id, results[1].document_id)
                self.assertNotEqual(results[0].version_id, results[1].version_id)
                children = self.store._get(f"/api/v1/nodes/{self.directory_of(key)}/children", "x")["items"]
                self.assertEqual([c["name"] for c in children], ["document"])  # no suffixed duplicate node
                held = {r: [i["content_version_id"] for i in self.store.receipt_versions(COLLECTOR_KIND, r)] for r in receipts}
                self.assertEqual(held[receipts[0]], [results[0].version_id])
                self.assertEqual(held[receipts[1]], [results[1].version_id])

    def test_concurrent_identical_puts_converge_on_one_version(self):
        results, errors = self.race("collector:" + "c" * 24, [(ONE, "rcpt-" + "ab12" * 6)] * 2)
        self.assertEqual(errors, [])
        self.assertEqual(results[0].version_id, results[1].version_id)
        self.assertEqual(len(self.store.versions(results[0].document_id)), 1)

    def test_an_abandoned_claim_with_no_file_is_taken_over_and_a_failed_upload_releases_its_claim(self):
        from unittest import mock
        from tools.substrate import docbank_document_store as module
        key = "receipt:D9"
        self.store._claim(key)  # a writer claimed the directory and died before uploading
        with mock.patch.object(module, "CLAIM_WAIT", 0.2), mock.patch.object(module, "CLAIM_STALE", 0.0):
            version = self.put(key, ONE)
        self.assertEqual(self.store.read(version.version_id), ONE)
        self.assertEqual(self.put(key, ONE), version)
        with self.assertRaises(DocumentStoreFailure):  # an upload refused by the daemon releases the claim it made
            with mock.patch.object(self.store.client, "call", side_effect=DocumentStoreFailure("backend-refused")):
                self.put("receipt:D10", ONE)
        self.assertEqual(self.put("receipt:D10", ONE).sha256, sha(ONE))

    def test_origin_fields_that_disagree_without_a_pin_are_refused_before_any_write(self):
        for extra in (dict(origin_key="collector:" + UPSTREAM, upstream_key=OTHER_UPSTREAM), dict(upstream_key=UPSTREAM),
                      dict(origin_key="receipt:D1", upstream_key=UPSTREAM, receipt_id="D2")):
            with self.subTest(extra=extra), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.put(ONE, expected_sha256=sha(ONE), provenance=extra)
            self.assertEqual(raised.exception.code, "invalid-provenance")
        self.assertEqual(self.store.audit_integrity()["checked"], 0)  # nothing was written
        self.assertEqual(self.store.changes(None).changes, ())

    def test_an_empty_or_malformed_cursor_is_expired_and_never_restarts_the_feed(self):
        self.put("receipt:D1", ONE)
        for bad in ("", 5):
            with self.subTest(cursor=bad), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.changes(bad)
            self.assertEqual(raised.exception.code, "cursor-expired")

    def test_an_explicit_empty_or_invalid_url_or_key_file_is_a_configuration_failure_not_a_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            key = root / "config/docbank.key"
            key.write_text(self.daemon_.key)
            key.chmod(0o600)
            (root / docbank_client.CONFIG_FILE).write_text(json.dumps(
                {"url": self.daemon_.url, "api_key_file": "config/docbank.key"}))
            self.assertIsInstance(registry.document_store("docbank", root=root), DocbankDocumentStore)
            for options in (dict(url=""), dict(api_key_file=""), dict(api_key=""), dict(url="http://127.0.0.1:abc"),
                            dict(api_key_file="config/missing.key")):
                with self.subTest(options=options), self.assertRaises(DocumentStoreFailure) as raised:
                    registry.document_store("docbank", root=root, **options)
                self.assertEqual(raised.exception.code, "backend-config")

    # -- Carbon round 3 (8b3c35c): deterministic interleavings ----------------------------------------------

    def hook(self, method, suffix, action, *, once=True):
        """Run ``action()`` just before (``before``) or after the first matching call; a deterministic interleaving."""
        real, state = self.store.client.send, {"done": False}

        def wrapped(verb, path, **options):
            hit = verb == method and path.endswith(suffix) and not (once and state["done"])
            if hit:
                state["done"] = True
                action("before")
            response = real(verb, path, **options)
            if hit:
                action("after")
            return response
        self.store.client.send = wrapped

    def count(self):
        return len(self.store._get("/api/v1/documents?path_prefix=" + self.store.vault_root + "/&page_size=250", "x")["items"])

    def test_a_put_that_supersedes_a_linked_version_is_refused_without_any_write(self):
        a1, b1 = self.put("receipt:D1", ONE), self.put("receipt:D2", TWO)
        self.store.mark_superseded(a1.version_id, b1.version_id)  # a cross-document link: no later version in A
        before = (self.count(), len(self.store.versions(a1.document_id)), len(self.store.versions(b1.document_id)))
        for extra in ({"origin_key": "receipt:D1"}, {"origin_key": "receipt:D3"}):
            with self.subTest(extra=extra), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.put(b"synthetic doc three\n", expected_sha256=sha(b"synthetic doc three\n"),
                               provenance={**extra, "supersedes": a1.version_id})
            self.assertEqual(raised.exception.code, "supersession-refused")
        self.assertEqual(before, (self.count(), len(self.store.versions(a1.document_id)),
                                  len(self.store.versions(b1.document_id))))
        self.assertEqual(self.put("receipt:D2", TWO, supersedes=a1.version_id), b1)  # the exact successor converges

    def test_a_link_made_by_a_concurrent_identical_call_converges_and_a_vanished_target_is_typed(self):
        a1, b1 = self.put("receipt:D1", ONE), self.put("receipt:D2", TWO)
        other = self.connect(self.daemon_)
        self.hook("PUT", f"/superseded-by/{b1.document_id}", lambda when: other.mark_superseded(a1.version_id, b1.version_id)
                  if when == "before" else None)
        self.assertEqual(self.store.mark_superseded(a1.version_id, b1.version_id).superseded_by, b1.version_id)
        self.assertEqual(list(self.store._successors(int(a1.document_id))), [int(b1.document_id)])
        c1, d1 = self.put("receipt:D3", ONE), self.put("receipt:D4", TWO)
        self.hook("PUT", f"/superseded-by/{d1.document_id}", lambda when: self.trash(d1) if when == "before" else None)
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.mark_superseded(c1.version_id, d1.version_id)
        self.assertEqual(raised.exception.code, "unknown-version")

    def test_a_trashed_successor_is_not_a_replacement(self):
        a1, b1 = self.put("receipt:D1", ONE), self.put("receipt:D2", TWO)
        self.store.mark_superseded(a1.version_id, b1.version_id)
        self.trash(b1)
        self.assertIsNone(self.store.versions(a1.document_id)[0].superseded_by)
        c1 = self.put("receipt:D3", b"synthetic doc three\n")
        self.assertEqual(self.store.mark_superseded(a1.version_id, c1.version_id).superseded_by, c1.version_id)

    def test_the_audit_ignores_a_file_named_like_the_root_and_never_reports_a_vanished_node_clean(self):
        store = self.connect(self.daemon_, vault_root="/solo")
        headers, body = _multipart("solo", ONE)  # a file named exactly like the root: docbank lists it for ``/solo/``
        self.store.client.call("POST", "/api/v1/uploads", expect=(200, 201), query={"parent_path": "/", "name": "solo"},
                               headers={"X-Docbank-Blob-Hash": sha(ONE), "X-Docbank-Blob-Size": str(len(ONE)), **headers},
                               body=body)
        report = store.audit_integrity()
        self.assertEqual((report["checked"], report["clean"]), (0, True))
        mine = self.put("receipt:D1", ONE)
        self.hook("GET", "/api/v1/documents", lambda when: self.trash(mine) if when == "after" else None)
        report = self.store.audit_integrity()
        self.assertFalse(report["clean"])
        self.assertEqual([i["problem"] for i in report["items"]], ["missing"])

    def test_a_retry_of_a_pinned_cross_document_successor_ignores_a_later_append_to_the_old_document(self):
        a1, b1 = self.put("receipt:D1", ONE), self.put("receipt:D2", TWO)
        self.store.mark_superseded(a1.version_id, b1.version_id)
        three = b"synthetic doc three\n"
        a2 = self.put("receipt:D1", three)  # an unrelated append: A1 stays superseded by B1, not by A2
        before = (self.count(), len(self.store.versions(a1.document_id)), len(self.store.versions(b1.document_id)))
        self.assertEqual(self.put("receipt:D2", TWO, supersedes=a1.version_id), b1)  # the exact retry converges
        for extra in ({"origin_key": "receipt:D1", "bytes": three}, {"origin_key": "receipt:D3", "bytes": three},
                      {"origin_key": "receipt:D3", "bytes": b"synthetic doc five\n"}):  # competing puts are refused
            raw = extra.pop("bytes")
            with self.subTest(extra=extra, size=len(raw)), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.put(raw, expected_sha256=sha(raw), provenance={**extra, "supersedes": a1.version_id})
            self.assertEqual(raised.exception.code, "supersession-refused")
        self.assertEqual(before, (self.count(), len(self.store.versions(a1.document_id)),
                                  len(self.store.versions(b1.document_id))))
        self.assertEqual(self.store.versions(a1.document_id)[1], a2)

    def test_a_node_trashed_just_before_its_verification_is_missing_not_clean(self):
        mine = self.put("receipt:D1", ONE)
        self.hook("POST", "/verify", lambda when: self.trash(mine) if when == "before" else None)
        report = self.store.audit_integrity()
        self.assertFalse(report["clean"])
        self.assertEqual([i["problem"] for i in report["items"]], ["missing"])

    def test_the_audit_verifies_the_enumerated_head_when_a_version_is_appended_meanwhile(self):
        first = self.put("receipt:D1", ONE)
        self.daemon_.blob(first.sha256).write_bytes(b"synthetic damaged bytes\n")
        other = self.connect(self.daemon_)
        self.hook("POST", "/verify", lambda when: other.put(TWO, expected_sha256=sha(TWO), provenance={
            "origin_key": "receipt:D1", "collector_receipt_id": COLLECTOR_RECEIPT}) if when == "before" else None)
        report = self.store.audit_integrity()
        self.assertFalse(report["clean"])
        self.assertIn(first.version_id, [i.get("version_id") or i.get("expected") and first.version_id for i in report["items"]])
        self.assertEqual(report["items"][0]["expected"], first.sha256)

    def test_a_writer_that_loses_its_claim_while_waiting_reclaims_instead_of_uploading_to_a_dead_claim(self):
        from unittest import mock
        from tools.substrate import docbank_document_store as module
        key = "receipt:D7"
        directory, mine = self.store._claim(key)
        self.assertTrue(mine)
        threading.Timer(0.5, self.store._release, args=(directory,)).start()
        with mock.patch.object(module, "CLAIM_WAIT", 5.0):
            version = self.connect(self.daemon_).put(ONE, expected_sha256=sha(ONE), provenance={"origin_key": key})
        self.assertEqual(self.store.read(version.version_id), ONE)
        live = self.store._find(key)
        self.assertEqual(live, int(version.document_id))
        node = self.store._node(live)
        self.assertNotEqual(node["parent_id"], directory)  # not in the released claim

    def test_a_claim_released_between_the_mkdir_conflict_and_the_lookup_is_claimed_again(self):
        key = "receipt:D8"
        directory, mine = self.store._claim(key)
        self.assertTrue(mine)
        path = node_dir(self.store.vault_root, key)
        other = self.connect(self.daemon_)
        real, state = other.client.send, {"done": False}

        def wrapped(verb, target, **options):
            if verb == "GET" and target == "/api/v1/path" and options.get("query", {}).get("path") == path and not state["done"]:
                state["done"] = True
                self.store._release(directory)  # the holder gives up after our mkdir answered ``exists``
            return real(verb, target, **options)
        other.client.send = wrapped
        version = other.put(ONE, expected_sha256=sha(ONE), provenance={"origin_key": key})
        self.assertEqual(other.read(version.version_id), ONE)

    def test_a_collector_origin_needs_a_well_formed_upstream_key_even_without_one_given(self):
        for key in ("collector:notahexkey", "collector:" + "A" * 24, "collector:" + "0f" * 11):
            with self.subTest(key=key), self.assertRaises(DocumentStoreFailure) as raised:
                self.put(key, ONE)
            self.assertEqual(raised.exception.code, "invalid-provenance")
        self.assertEqual(self.count(), 0)

    def test_a_missing_blob_of_an_older_version_is_an_integrity_failure_not_a_crash(self):
        first = self.put("receipt:D1", ONE)
        self.put("receipt:D1", TWO)
        self.daemon_.blob(first.sha256).unlink()
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.read(first.version_id)
        self.assertEqual(raised.exception.code, "integrity-mismatch")
        self.assertIs(self.store.verify_integrity(first.version_id), False)

    def test_the_feed_loses_no_version_when_a_node_gained_several_before_it_was_read(self):
        versions = [self.put("receipt:D1", f"synthetic revision {n}\n".encode()) for n in range(4)]
        seen = self.store.changes(None).changes
        self.assertEqual(set(seen), {v.version_id for v in versions})
        page = self.store.changes(None, limit=1)
        rest = self.store.changes(page.cursor)
        self.assertEqual(set(page.changes) | set(rest.changes), {v.version_id for v in versions})

    def test_a_digest_mismatch_sends_nothing(self):
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.put(ONE, expected_sha256=sha(TWO), provenance={"origin_key": "receipt:D1"})
        self.assertEqual(raised.exception.code, "digest-mismatch")
        self.assertEqual(self.store.audit_integrity()["checked"], 0)

    def test_provenance_without_an_origin_is_refused(self):
        for bad in ({}, {"origin_key": "../escape"}, {"origin_key": "other:D1"}):
            with self.subTest(provenance=bad), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.put(ONE, expected_sha256=sha(ONE), provenance=bad)
            self.assertEqual(raised.exception.code, "invalid-provenance")

    def test_a_superseded_chain_across_nodes_and_idempotent_marking(self):
        a, b, c = (self.put("receipt:D" + n, raw) for n, raw in (("1", ONE), ("2", TWO), ("3", b"synthetic three\n")))
        self.assertEqual(self.store.mark_superseded(a.version_id, b.version_id).superseded_by, b.version_id)
        self.assertEqual(self.store.mark_superseded(a.version_id, b.version_id).superseded_by, b.version_id)
        self.store.mark_superseded(b.version_id, c.version_id)
        self.assertEqual([self.store.get_version(v.version_id).superseded_by for v in (a, b, c)],
                         [b.version_id, c.version_id, None])
        for old, new in ((c, a), (a, a), (a, c)):  # a cycle, a self link, a second successor
            with self.subTest(old=old.version_id[:4], new=new.version_id[:4]), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.mark_superseded(old.version_id, new.version_id)
            self.assertEqual(raised.exception.code, "supersession-refused")

    def test_a_read_whose_bytes_differ_from_the_recorded_hash_fails_closed_and_a_missing_blob_too(self):
        version = self.put("receipt:D1", ONE)
        self.daemon_.blob(version.sha256).write_bytes(b"synthetic damaged bytes\n")
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.read(version.version_id)
        self.assertEqual(raised.exception.code, "integrity-mismatch")
        self.daemon_.blob(version.sha256).unlink()
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.read(version.version_id)
        self.assertEqual(raised.exception.code, "integrity-mismatch")
        self.assertIs(self.store.verify_integrity(version.version_id), False)
        report = self.store.audit_integrity()
        self.assertEqual((report["clean"], report["mismatches"]), (False, 1))

    def test_a_daemon_without_the_restrictions_route_needs_an_upgrade(self):
        from unittest import mock
        real = docbank_client.Client.send

        def old_daemon(client, method, path, **options):
            if path == "/api/v1/restrictions":
                return docbank_client.Response(404, {}, b"{}", None)
            return real(client, method, path, **options)
        with mock.patch.object(docbank_client.Client, "send", old_daemon), self.assertRaises(DocumentStoreFailure) as raised:
            self.connect(self.daemon_)
        self.assertEqual(raised.exception.code, "daemon-upgrade-required")

    def test_a_changes_cursor_past_the_head_or_of_another_vault_is_expired(self):
        self.put("receipt:D1", ONE)
        cursor = self.store.changes(None).cursor
        other = self.connect(self.daemon())
        with self.assertRaises(DocumentStoreFailure) as raised:
            other.changes(cursor)
        self.assertEqual(raised.exception.code, "cursor-expired")

    def test_a_malformed_url_port_key_or_vault_root_is_a_typed_configuration_failure(self):
        for url in ("http://127.0.0.1:abc", "http://127.0.0.1:99999", "http://[::1", "http://127.0.0.1/path", "", None):
            with self.subTest(url=url), self.assertRaises(DocumentStoreFailure) as raised:
                docbank_client.Client(url, "key")
            self.assertEqual(raised.exception.code, "backend-config")
        for key in ("", "two words", None, "bad\nkey"):
            with self.subTest(key=key), self.assertRaises(DocumentStoreFailure) as raised:
                docbank_client.Client("http://127.0.0.1:1", key)
            self.assertEqual(raised.exception.code, "backend-config")
        for root in ("librarian", "/", "/a/../b", "/a//b", "/a/", "/a\nb", ""):
            with self.subTest(vault_root=root), self.assertRaises(DocumentStoreFailure) as raised:
                self.connect(self.daemon_, vault_root=root)
            self.assertEqual(raised.exception.code, "backend-config")

    def test_the_client_refuses_a_remote_plain_http_url_and_an_open_key_file(self):
        with self.assertRaises(DocumentStoreFailure) as raised:
            docbank_client.Client("http://docbank.example.test", "key")
        self.assertEqual(raised.exception.code, "backend-config")
        path = self.daemon_.key_file()
        path.chmod(0o644)
        with self.assertRaises(DocumentStoreFailure):
            docbank_client.read_key(path)


class InstanceCase(DaemonCase):
    """A catalog instance, a scratch daemon and the docbank backend bound to that instance."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "instance"
        (self.root / "config").mkdir(parents=True)
        ledger.initialize(self.root)
        catalog.initialize(self.root)
        self.outside = Path(directory.name) / "drop"
        self.outside.mkdir()
        self.daemon_ = self.daemon()
        self.store = self.connect(self.daemon_, root=self.root)

    def submit(self, sid, raw, **extra):
        path = self.outside / (sid + ".md")
        path.write_bytes(raw)
        value = upload.descriptor(submission_id=sid, format_name="text", name=sid + ".md", actor="test-runner",
                                  reason="Docbank backend test", **extra)
        return upload.submit(self.root, path, value)["records"]

    def put(self, ids, raw, **extra):
        return self.store.put(raw, expected_sha256=sha(raw), provenance={"artifact_id": ids["artifact_id"], **extra})

    def test_a_receipt_or_origin_that_disagrees_with_the_pin_is_refused_before_any_write(self):
        ids = self.submit("sub-1", ONE)
        cases = (dict(receipt_id="D99"), dict(origin_key="receipt:D99"),
                 dict(upstream_key=UPSTREAM, origin_key="collector:" + OTHER_UPSTREAM), dict(upstream_key="not-hex"),
                 dict(collector_receipt_id="rcpt-bad"), dict(upstream_key=UPSTREAM, origin_key="receipt:" + ids["receipt_id"]))
        for extra in cases:
            with self.subTest(extra=extra), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.put(ONE, expected_sha256=sha(ONE), provenance={"artifact_id": ids["artifact_id"], **extra})
            self.assertEqual(raised.exception.code, "invalid-provenance")
        self.assertEqual(self.store.audit_integrity()["checked"], 0)
        self.assertEqual(identity_map.bindings(self.root), [])

    def test_a_trashed_bound_document_is_missing_for_the_audit_and_not_a_rebind_candidate(self):
        ids = self.submit("sub-1", ONE)
        version = self.put(ids, ONE, upstream_key=UPSTREAM, collector_receipt_id=COLLECTOR_RECEIPT)
        node = self.store._node(int(version.document_id))
        self.store.client.call("POST", f"/api/v1/nodes/{node['id']}/trash", headers={"If-Match": str(node["revision"])})
        [item] = [i for i in self.store.audit_integrity()["items"] if i.get("record") == ids["artifact_id"]]
        self.assertEqual(item["problem"], "missing")
        with self.assertRaises(integrity.IntegrityMismatch):
            identity_map.read_verified(self.root, self.store, version.version_id)
        self.assertEqual(self.store.rebind_candidates(), [])
        report = identity_map.rebind(self.root, self.store, [])
        self.assertEqual(report["unbound"], [ids["artifact_id"]])
    def bank_state(self):
        return (self.store._get("/api/v1/documents?path_prefix=/librarian/&page_size=250", "x")["items"] and
                sorted((i["node_id"], i["content_version_id"]) for i in self.store._get(
                    "/api/v1/documents?path_prefix=/librarian/&page_size=250", "x")["items"]))

    def test_a_bound_artifact_is_refused_before_any_upload_under_another_origin_or_receipt(self):
        ids = self.submit("sub-1", ONE)
        bound = self.put(ids, ONE, upstream_key=UPSTREAM, collector_receipt_id=COLLECTOR_RECEIPT)
        before, row = self.bank_state(), identity_map.bindings(self.root)
        for extra in (dict(), dict(upstream_key=UPSTREAM), dict(upstream_key=UPSTREAM, collector_receipt_id="rcpt-" + "cd34" * 6),
                      dict(upstream_key=OTHER_UPSTREAM, collector_receipt_id=COLLECTOR_RECEIPT)):
            with self.subTest(extra=extra), self.assertRaises(DocumentStoreFailure) as raised:
                self.put(ids, ONE, **extra)
            self.assertEqual(raised.exception.code, "binding-refused")
            self.assertEqual((self.bank_state(), identity_map.bindings(self.root)), (before, row))
        self.assertEqual(self.put(ids, ONE, upstream_key=UPSTREAM, collector_receipt_id=COLLECTOR_RECEIPT), bound)
        self.assertEqual(len(self.store.rebind_candidates()), 1)  # a rebind stays unambiguous

    def test_a_bound_successor_is_refused_before_any_upload_under_a_conflicting_predecessor(self):
        first, second, third = (self.submit("sub-" + n, raw, **extra) for n, raw, extra in (
            ("1", ONE, {}), ("2", TWO, {}), ("3", b"synthetic doc three\n", {})))
        a = self.put(first, ONE)
        b = self.put(second, TWO, supersedes=a.version_id)
        c = self.put(third, b"synthetic doc three\n", supersedes=b.version_id)
        before = self.bank_state()
        with self.assertRaises(DocumentStoreFailure) as raised:  # b is bound as a's successor: not c's
            self.put(second, TWO, supersedes=c.version_id)
        self.assertIn(raised.exception.code, ("binding-refused", "supersession-refused"))
        self.assertEqual(self.bank_state(), before)
        self.assertEqual(self.put(second, TWO, supersedes=a.version_id).version_id, b.version_id)  # the exact retry converges


    def trash_node(self, version):
        node = self.store._node(int(version.document_id))
        self.store.client.call("POST", f"/api/v1/nodes/{node['id']}/trash", headers={"If-Match": str(node["revision"])})

    def test_a_bound_successor_retried_without_supersedes_converges_without_an_orphan_upload(self):
        first, second = self.submit("sub-1", ONE), self.submit("sub-2", TWO)
        a = self.put(first, ONE)
        b = self.put(second, TWO, supersedes=a.version_id)  # b lives in a's node, not in a node of its own origin
        before, row = self.bank_state(), identity_map.bindings(self.root)
        self.assertEqual(self.put(second, TWO), b)
        self.assertEqual((self.bank_state(), identity_map.bindings(self.root)), (before, row))

    def test_an_artifact_whose_bound_handle_is_gone_is_refused_before_any_upload(self):
        first, second = self.submit("sub-1", ONE), self.submit("sub-2", TWO)
        a = self.put(first, ONE)
        b = self.put(second, TWO)
        self.trash_node(b)  # the bound handle is no longer in the bank (rebind first)
        before, row = self.bank_state(), identity_map.bindings(self.root)
        for extra in (dict(), dict(supersedes=a.version_id)):
            with self.subTest(extra=extra), self.assertRaises(DocumentStoreFailure) as raised:
                self.put(second, TWO, **extra)
            self.assertEqual(raised.exception.code, "binding-refused")
            self.assertEqual((self.bank_state(), identity_map.bindings(self.root)), (before, row))

    def test_a_vanished_bound_node_is_one_mismatch_with_its_catalog_record(self):
        ids = self.submit("sub-1", ONE)
        gone = self.put(ids, ONE)
        kept = self.put(self.submit("sub-2", TWO), TWO)
        self.trash_node(gone)
        report = self.store.audit_integrity()
        self.assertEqual((report["checked"], report["mismatches"], report["clean"]), (2, 1, False))
        [item] = report["items"]
        self.assertEqual((item["problem"], item["record"]), ("missing", ids["artifact_id"]))
        self.assertEqual(self.store.read(kept.version_id), TWO)


class IdentityMapTests(InstanceCase):
    def test_put_binds_the_version_in_the_identity_map_with_a_matching_hash(self):
        ids = self.submit("sub-1", ONE)
        version = self.put(ids, ONE, upstream_key=UPSTREAM, collector_receipt_id=COLLECTOR_RECEIPT)
        [row] = identity_map.bindings(self.root, backend_kind="docbank")
        self.assertEqual((row["backend_version_id"], row["backend_document_id"], row["backend_blob_sha256"],
                          row["origin_key"], row["collector_receipt_id"]),
                         (version.version_id, version.document_id, sha(ONE), "collector:" + UPSTREAM, COLLECTOR_RECEIPT))
        self.assertEqual(identity_map.read_verified(self.root, self.store, version.version_id), ONE)

    def test_bytes_that_are_not_the_catalog_pin_are_refused_before_anything_is_sent(self):
        ids = self.submit("sub-1", ONE)
        with self.assertRaises(integrity.IntegrityMismatch):
            self.put(ids, TWO)
        self.assertEqual(self.store.audit_integrity()["checked"], 0)
        self.assertEqual(identity_map.bindings(self.root), [])

    def test_a_bank_that_stored_other_bytes_than_the_pin_is_refused_at_bind(self):
        ids = self.submit("sub-1", ONE)
        bank = self.store.put(TWO, expected_sha256=sha(TWO), provenance={"origin_key": "receipt:other"})
        with self.assertRaises(integrity.IntegrityMismatch):
            identity_map.bind(self.root, self.store, ids["artifact_id"], bank)
        self.assertEqual(identity_map.bindings(self.root), [])

    def test_a_read_that_no_longer_matches_the_pin_fails_closed(self):
        ids = self.submit("sub-1", ONE)
        version = self.put(ids, ONE)
        self.daemon_.blob(sha(ONE)).write_bytes(b"synthetic damaged bytes\n")
        with self.assertRaises(integrity.IntegrityMismatch):
            identity_map.read_verified(self.root, self.store, version.version_id)
        report = integrity.audit(self.root, stores=[self.store])
        self.assertFalse(report["clean"])

    def test_an_unchanged_item_re_collected_under_a_new_receipt_binds_a_second_artifact(self):
        first = self.submit("sub-1", ONE)
        second = self.submit("sub-2", ONE)
        a = self.put(first, ONE, upstream_key=UPSTREAM, collector_receipt_id=COLLECTOR_RECEIPT)
        b = self.put(second, ONE, upstream_key=UPSTREAM, collector_receipt_id="rcpt-" + "cd34" * 6)
        self.assertEqual(a.document_id, b.document_id)
        self.assertEqual(len(identity_map.bindings(self.root, backend_kind="docbank")), 2)

    def test_a_retry_of_an_older_artifact_after_a_newer_receipt_keeps_its_binding(self):
        first, second = self.submit("sub-1", ONE), self.submit("sub-2", TWO)
        keys = dict(upstream_key=UPSTREAM)
        a = self.put(first, ONE, collector_receipt_id=COLLECTOR_RECEIPT, **keys)
        self.put(second, TWO, collector_receipt_id="rcpt-" + "cd34" * 6, **keys)
        self.assertEqual(self.put(first, ONE, collector_receipt_id=COLLECTOR_RECEIPT, **keys).version_id, a.version_id)
        self.assertEqual(len(self.store.versions(a.document_id)), 2)

    def test_rebind_restores_two_receipts_of_one_unchanged_item_by_artifact(self):
        ids = [self.submit("sub-1", ONE), self.submit("sub-2", ONE)]
        receipts = (COLLECTOR_RECEIPT, "rcpt-" + "cd34" * 6)
        for i, r in zip(ids, receipts):
            self.put(i, ONE, upstream_key=UPSTREAM, collector_receipt_id=r)
        daemon = self.daemon()
        seeder = self.connect(daemon)
        for r in receipts:
            seeder.put(ONE, expected_sha256=sha(ONE), provenance={"origin_key": "collector:" + UPSTREAM,
                                                                  "collector_receipt_id": r})
        fresh = self.connect(daemon, root=self.root)
        report = identity_map.rebind(self.root, fresh, fresh.rebind_candidates())
        self.assertEqual((report["rebound"], report["unbound"], report["unmatched"]), (2, [], []))
        handles = {r["artifact_id"]: r["backend_version_id"] for r in identity_map.bindings(self.root, backend_kind="docbank")}
        self.assertEqual(len(set(handles.values())), 2)
        for handle in handles.values():
            self.assertEqual(identity_map.read_verified(self.root, fresh, handle), ONE)

    def test_a_rendition_is_never_put_and_cannot_collide_with_its_original(self):
        from tools.extraction import extract
        ids = self.submit("sub-1", ONE)
        prepared = extract.run(self.root, "prepare", ids["receipt_id"], "text")
        extract.run(self.root, "verify", ids["receipt_id"], "text")
        state = catalog.status(self.root)["state_token"]
        extract.run(self.root, "register", ids["receipt_id"], "text", "test-runner", state)
        rendition = next(r for r in catalog.read_records(self.root, receipt=ids["receipt_id"])["records"]
                         if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        raw = (self.root / prepared["rendition"]).read_bytes()
        for order in ("rendition-first", "original-first"):
            with self.subTest(order=order):
                if order == "original-first":
                    original = self.put(ids, ONE)
                with self.assertRaises(DocumentStoreFailure) as raised:
                    self.store.put(raw, expected_sha256=sha(raw), provenance={"artifact_id": rendition["id"]})
                self.assertEqual(raised.exception.code, "invalid-provenance")
        self.assertEqual([r["artifact_id"] for r in identity_map.bindings(self.root, backend_kind="docbank")],
                         [ids["artifact_id"]])
        self.assertEqual(self.store.read(original.version_id), ONE)
        self.assertEqual(len(self.store.versions(original.document_id)), 1)

    def test_catalog_supersession_reaches_the_bank_when_both_originals_are_bound(self):
        old = self.submit("sub-1", ONE)
        new = self.submit("sub-2", TWO, **{})
        # a correction is a catalog relationship; submit it through intake as one
        path = self.outside / "sub-3.md"
        path.write_bytes(b"synthetic doc three\n")
        value = upload.descriptor(submission_id="sub-3", format_name="text", name="sub-3.md", actor="test-runner",
                                  reason="Docbank backend test", correction_of="sub-1")
        corrected = upload.submit(self.root, path, value)["records"]
        first = self.put(old, ONE)
        second = self.put(corrected, b"synthetic doc three\n")
        self.assertEqual(self.store.get_version(first.version_id).superseded_by, second.version_id)
        self.assertIsNone(self.store.get_version(second.version_id).superseded_by)
        self.assertEqual(new["artifact_id"], "A-upload-sub-2-original")

    def test_rebind_after_a_vault_wipe_and_reseed_uses_the_receipt_lookup(self):
        ids = [self.submit("sub-1", ONE), self.submit("sub-2", TWO)]
        keys = (dict(upstream_key=UPSTREAM, collector_receipt_id=COLLECTOR_RECEIPT), {})
        before = [self.put(i, raw, **k) for i, raw, k in zip(ids, (ONE, TWO), keys)]
        state = catalog.status(self.root)["state_token"]
        daemon = self.daemon()  # a wiped, re-seeded vault: other node and version IDs
        seeder = self.connect(daemon)
        for i, raw, k in zip(ids, (ONE, TWO), keys):
            seeder.put(raw, expected_sha256=sha(raw), provenance={"receipt_id": i["receipt_id"], **k})
        fresh = self.connect(daemon, root=self.root)
        self.assertEqual(fresh.audit_integrity()["mismatches"], 2)  # the old handles are gone: reported, not hidden
        candidates = fresh.rebind_candidates()
        report = identity_map.rebind(self.root, fresh, candidates)
        self.assertEqual((report["rebound"], report["unbound"], report["unmatched"]), (2, [], []))
        rows = {r["artifact_id"]: r for r in identity_map.bindings(self.root, backend_kind="docbank")}
        for old, ident in zip(before, ids):
            self.assertNotEqual(rows[ident["artifact_id"]]["backend_version_id"], old.version_id)
            self.assertEqual(identity_map.read_verified(
                self.root, fresh, rows[ident["artifact_id"]]["backend_version_id"]), ONE if ident is ids[0] else TWO)
        self.assertEqual(catalog.status(self.root)["state_token"], state)


class ConfigTests(unittest.TestCase):
    def test_settings_come_from_the_ignored_instance_file_and_a_key_file_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            key = root / "config/docbank.key"
            key.write_text("example-key\n")
            key.chmod(0o600)
            (root / docbank_client.CONFIG_FILE).write_text(json.dumps(
                {"url": "http://127.0.0.1:1", "api_key_file": "config/docbank.key", "vault_root": "/example"}))
            self.assertEqual(docbank_client.load_config(root)["vault_root"], "/example")
            with self.assertRaises(DocumentStoreFailure) as raised:  # nothing listens on port 1
                registry.document_store("docbank", root=root)
            self.assertEqual(raised.exception.code, "backend-unavailable")
            (root / docbank_client.CONFIG_FILE).write_text(json.dumps({"url": "http://127.0.0.1:1", "api_key": "x"}))
            with self.assertRaises(DocumentStoreFailure) as raised:
                registry.document_store("docbank", root=root)
            self.assertEqual(raised.exception.code, "backend-config")

    def test_no_settings_is_a_configuration_failure(self):
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(DocumentStoreFailure) as raised:
            registry.document_store("docbank", root=directory)
        self.assertEqual(raised.exception.code, "backend-config")


if __name__ == "__main__":
    unittest.main()
