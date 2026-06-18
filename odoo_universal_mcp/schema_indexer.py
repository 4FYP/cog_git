"""
LlamaIndex-based Odoo Schema RAG.

Builds an in-memory vector index of all Odoo models + fields at connect time.
AI calls odoo_schema_search(query) to find relevant model names + key fields
without extra ir.model XML-RPC round-trips.
"""

import threading
from typing import Optional

from llama_index.core import VectorStoreIndex, Document, Settings
from llama_index.core.retrievers import VectorIndexRetriever
from llama_index.embeddings.huggingface import HuggingFaceEmbedding

_EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

# Singleton embed model — loaded once, reused across all sessions
_embed: Optional[HuggingFaceEmbedding] = None
_embed_lock = threading.Lock()


def _get_embed() -> HuggingFaceEmbedding:
    global _embed
    if _embed is None:
        with _embed_lock:
            if _embed is None:
                _embed = HuggingFaceEmbedding(model_name=_EMBED_MODEL)
    return _embed


class OdooSchemaIndex:
    def __init__(self):
        self._index: Optional[VectorStoreIndex] = None
        self._model_map: dict = {}
        self._ready = False
        self._lock = threading.Lock()
        self.error: Optional[str] = None

    def build(self, odoo_client) -> None:
        """Fetch all Odoo models + fields and build a vector index. Run in a background thread."""
        try:
            # Fetch all non-transient models
            models = odoo_client.search_read(
                "ir.model",
                domain=[("transient", "=", False)],
                fields=["name", "model", "info"],
                limit=2000,
            )

            # Fetch all stored, non-o2m fields in one call
            all_fields = odoo_client.search_read(
                "ir.model.fields",
                domain=[
                    ("ttype", "not in", ["one2many", "reference"]),
                    ("store", "=", True),
                ],
                fields=["model_id", "name", "field_description", "ttype"],
                limit=20000,
            )

            # Group fields by model id
            fields_by_mid: dict[int, list] = {}
            for f in all_fields:
                mid = f["model_id"][0] if isinstance(f["model_id"], list) else f["model_id"]
                fields_by_mid.setdefault(mid, []).append(f)

            # Build one Document per model
            docs: list[Document] = []
            model_map: dict = {}

            for m in models:
                mid = m["id"]
                mmodel = m["model"]
                mlabel = m["name"]
                minfo = (m.get("info") or "").strip()

                mfields = fields_by_mid.get(mid, [])[:40]

                field_lines = [
                    f"  {f['name']} ({f['ttype']}): {f['field_description']}"
                    for f in mfields
                ]

                content = f"Model: {mmodel}\nLabel: {mlabel}\n"
                if minfo:
                    content += f"Description: {minfo}\n"
                content += "Fields:\n" + "\n".join(field_lines)

                model_map[mmodel] = {
                    "model": mmodel,
                    "label": mlabel,
                    "fields": [
                        {
                            "name": f["name"],
                            "type": f["ttype"],
                            "label": f["field_description"],
                        }
                        for f in mfields
                    ],
                }
                docs.append(Document(
                    text=content,
                    metadata={"model": mmodel, "label": mlabel},
                ))

            # Configure LlamaIndex settings — no LLM needed for retrieval
            Settings.embed_model = _get_embed()
            Settings.llm = None

            index = VectorStoreIndex.from_documents(docs, show_progress=False)

            with self._lock:
                self._index = index
                self._model_map = model_map
                self._ready = True

            print(f"[SchemaIndex] Ready — {len(docs)} models, {len(all_fields)} fields indexed")

        except Exception as e:
            self.error = str(e)
            print(f"[SchemaIndex] Build failed: {e}")

    def search(self, query: str, top_k: int = 5) -> list[dict]:
        """Return top-k matching models for a natural-language query."""
        with self._lock:
            if not self._ready or self._index is None:
                return []

        retriever = VectorIndexRetriever(index=self._index, similarity_top_k=top_k)
        nodes = retriever.retrieve(query)

        results = []
        seen: set[str] = set()
        for node in nodes:
            mname = node.metadata.get("model", "")
            if mname and mname not in seen and mname in self._model_map:
                seen.add(mname)
                results.append(self._model_map[mname])
        return results

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._ready


# ── Session registry ──────────────────────────────────────────────────────────
_registry: dict[str, OdooSchemaIndex] = {}
_registry_lock = threading.Lock()


def build_for_session(session_id: str, odoo_client) -> None:
    """Create a fresh index for the session and build it in a background thread."""
    idx = OdooSchemaIndex()
    with _registry_lock:
        _registry[session_id] = idx
    threading.Thread(target=idx.build, args=(odoo_client,), daemon=True).start()


def get_index(session_id: str) -> Optional[OdooSchemaIndex]:
    with _registry_lock:
        return _registry.get(session_id)


def drop_session(session_id: str) -> None:
    with _registry_lock:
        _registry.pop(session_id, None)
