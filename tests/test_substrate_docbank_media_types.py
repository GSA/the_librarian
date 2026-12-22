"""The docbank adapter names the real media type of structured text files (Kata 8qqe). Synthetic names only."""
import unittest

from tools.substrate import docbank_document_store as store


class StructuredTextMediaTypes(unittest.TestCase):
    def test_json_csv_and_yaml_names_are_sent_with_their_real_type(self):
        for name, expected in (("data.json", "application/json"), ("table.csv", "text/csv"),
                               ("config.yaml", "application/yaml"), ("config.yml", "application/yaml"),
                               ("DATA.JSON", "application/json")):
            with self.subTest(name=name):
                self.assertEqual(store.media_type(name), expected)
                self.assertIn(f"Content-Type: {expected}\r\n", store._multipart(name, b"x")[1].decode())

    def test_an_unknown_extension_keeps_the_generic_type(self):
        for name in ("blob.bin", "noextension", "archive.tar.zz"):
            with self.subTest(name=name):
                self.assertEqual(store.media_type(name), "application/octet-stream")


if __name__ == "__main__":
    unittest.main()
