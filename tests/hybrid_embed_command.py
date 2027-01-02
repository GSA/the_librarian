"""A stand-in embedding command for tests: ``{"texts": [...]}`` on standard input, ``{"vectors": ...}`` out."""
import json
import sys

from tests.hybrid_fixture import ConceptEmbedder

if __name__ == "__main__":
    json.dump({"vectors": ConceptEmbedder().embed(json.load(sys.stdin)["texts"])}, sys.stdout)
