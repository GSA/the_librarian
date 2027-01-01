"""Synthetic corpus and a concept-table embedder shared by the hybrid search tests and eval (Kata bdq2).

No model, network or real document is involved. ``ConceptEmbedder`` maps words of one concept to one dimension, so
a paraphrase that shares no word with its target still lands near it; that is what a real model adds over BM25.
Every text is written here."""
import hashlib
import json
import re
import sys

from tools.hybrid import providers

CONCEPTS = (
    {"send", "sends", "sending", "share", "shares", "transmit", "transmits", "export", "exports", "deliver",
     "delivers", "transfer", "transfers"},
    {"agency", "partner", "external", "outside", "outsider", "bureau", "organization"},
    {"data", "files", "file", "records", "record", "information"},
    {"backup", "backups", "archive", "archives", "restore", "restores", "copy", "copies"},
    {"password", "passwords", "credential", "credentials", "login", "secret"},
    {"rotate", "rotates", "rotation", "renew", "renews", "expire", "expires"},
    {"vacation", "leave", "holiday", "absence", "time"},
    {"request", "requests", "approve", "approval", "approvals", "approver"},
)
SLOTS = len(CONCEPTS) + 8


def fake_config(dtype="float32", scope="all", model="concept-v1", **extra):
    return providers.parse({"schema": providers.SCHEMA, "dtype": dtype, "scope": scope, "min_similarity": 0.5,
                            "max_chars": 1200, "provider": {"kind": "local-hash", "dimension": SLOTS,
                                                            "model": model, "batch_size": 4}} | extra)


class ConceptEmbedder:
    """An offline embedder counting calls and texts; ``fail`` makes the next call raise."""

    def __init__(self, config=None):
        self.dimension = SLOTS
        self.calls, self.texts, self.fail = 0, 0, None

    def embed(self, texts):
        self.calls += 1
        self.texts += len(texts)
        if self.fail:
            raise providers.EmbeddingFailure(self.fail)
        return [self._one(text) for text in texts]

    @staticmethod
    def _one(text):
        vector = [0.0] * SLOTS
        for word in re.findall(r"[^\W_]+", text.lower()):
            for number, concept in enumerate(CONCEPTS):
                if word in concept:
                    vector[number] += 1.0
                    break
            else:
                vector[len(CONCEPTS) + hashlib.blake2b(word.encode(), digest_size=2).digest()[0] % 8] += 0.2
        return vector


DOCUMENTS = {
    "outbound.md": "# Outbound transfers\n\nThe platform exports records to the partner bureau every night. "
                   "Delivery uses a secure channel.\n",
    "restore.md": "# Restore drill\n\nArchive copies are restored each quarter to prove the backups work.\n",
    "credentials.md": "# Credential care\n\nA login secret must be renewed before it expires.\n",
    "leave.md": "# Time away\n\nVacation leave needs approval from a manager.\n",
    "glossary.md": "# Glossary\n\nAgency: an outside organization. Bureau: part of an agency.\n",
}
# (query, expected document, tag). Paraphrases share no word with the passage they should find.
CASES = (
    ("how does the system send data to an outside agency", "outbound.md", "paraphrase"),
    ("how do we confirm the archive copies can be restored", "restore.md", "paraphrase"),
    ("when must a login secret be renewed", "credentials.md", "paraphrase"),
    ("can a worker take a holiday without sign off", "leave.md", "paraphrase"),
    ("exports records", "outbound.md", "keyword"),
    ("restore drill", "restore.md", "keyword"),
    ("credential care", "credentials.md", "keyword"),
)
ABSENT = ("zzquxvalve", "plasma conduit schematic", "quarterly moonbase budget")


def write(fixture, documents=None):
    """Write ``documents`` (default ``DOCUMENTS``) under the fixture root and publish them."""
    documents = DOCUMENTS if documents is None else documents
    (fixture.root / "documents").mkdir(exist_ok=True)
    for name, text in documents.items():
        (fixture.root / "documents" / name).write_text(text)
    fixture.config["documents"] = [{"path": f"documents/{name}", "role": "toolkit-documentation", "context": []}
                                   for name in documents]
    fixture.build()


def write_embedding_config(root, **settings):
    """``config/embedding.local.json`` running the concept embedder as an external command."""
    (root / "config").mkdir(exist_ok=True)
    body = {"schema": providers.SCHEMA, "min_similarity": 0.5, "scope": "all", **settings,
            "provider": {"kind": "command", "model": "concept-v1", "dimension": SLOTS,
                         "argv": [sys.executable, "-m", "tests.hybrid_embed_command"]}}
    (root / providers.CONFIG).write_text(json.dumps(body))
