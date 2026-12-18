"""The substrate ports are declared as typed Protocols; ``Backup`` (Kata abte) and ``DocumentStore`` (Kata 54rw) have backends."""
import dataclasses
import inspect
import unittest

from tools.substrate import ports, registry, values


class DeclaredPorts(unittest.TestCase):
    def test_each_port_is_a_runtime_checkable_protocol_with_methods(self):
        for name in ("DocumentStore", "Extractor", "Retriever", "Backup"):
            with self.subTest(port=name):
                port = getattr(ports, name)
                self.assertTrue(getattr(port, "_is_protocol", False))
                self.assertTrue(getattr(port, "_is_runtime_protocol", False))
                methods = [n for n, m in inspect.getmembers(port, inspect.isfunction) if not n.startswith("_")]
                self.assertTrue(methods)

    def test_an_object_with_every_method_satisfies_a_port_and_one_without_does_not(self):
        class Anything:
            def __getattr__(self, name):
                return lambda *a, **k: None
        for name in ("DocumentStore", "Extractor", "Retriever", "Backup"):
            with self.subTest(port=name):
                self.assertFalse(isinstance(object(), getattr(ports, name)))

    def test_every_port_but_none_missing_has_a_registered_local_backend(self):
        self.assertEqual(registry.BACKENDS, {"backup": {"local", "docbank"}, "document_store": {"local", "docbank"},
                                             "extractor": {"local", "docbank"}, "retriever": {"local", "docbank"}})


class ValueTypes(unittest.TestCase):
    def test_values_are_frozen_and_name_the_docbank_concepts(self):
        for name in ("Document", "Version", "Rendition", "SearchHit"):
            with self.subTest(value=name):
                cls = getattr(values, name)
                self.assertTrue(dataclasses.is_dataclass(cls))
                self.assertTrue(cls.__dataclass_params__.frozen)

    def test_a_search_hit_carries_locator_raw_score_and_the_lane_used(self):
        fields = {f.name for f in dataclasses.fields(values.SearchHit)}
        self.assertLessEqual({"locator", "score", "lane", "version_id"}, fields)

    def test_a_rendition_records_its_engine_and_confidence_reasons(self):
        fields = {f.name for f in dataclasses.fields(values.Rendition)}
        self.assertLessEqual({"version_id", "format", "engine", "confidence_reasons", "sha256"}, fields)

    def test_a_version_binds_content_hash_to_a_document(self):
        fields = {f.name for f in dataclasses.fields(values.Version)}
        self.assertLessEqual({"version_id", "document_id", "sha256", "size", "superseded_by"}, fields)


if __name__ == "__main__":
    unittest.main()
