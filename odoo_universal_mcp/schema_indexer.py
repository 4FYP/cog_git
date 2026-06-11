"""
Odoo Schema Indexer — auto-indexes models and fields into ChromaDB per DB.

On startup, fetches every installed model + its fields from Odoo and stores
them in a per-DB ChromaDB collection.  Before each AI call, the agent
searches this index with the user's message and injects the top matching
model/field definitions into the system prompt.

Switching .env to a different DB → a fresh collection is built automatically.
"""
from __future__ import annotations
import hashlib
import logging
import os
from pathlib import Path

_log = logging.getLogger(__name__)

_DB_PATH = str(Path(__file__).parent / "chroma_db")

# in-process cache: db_name → _SchemaStore instance
_stores: dict = {}

# Odoo technical/system models to skip (not useful for AI context)
_SKIP_MODELS = {
    "ir.rule", "ir.model.access", "ir.config_parameter",
    "ir.model.fields.selection", "ir.model.relation",
    "ir.actions.act_url", "ir.actions.client",
    "base.setup.act", "base.import.module.mapping",
    "bus.bus", "mail.channel.rtc.session",
    "ir.logging", "ir.cron",
}

# Field attributes to retrieve from Odoo
_FIELD_ATTRS = ["string", "type", "required", "readonly", "help", "selection", "relation"]

# Only index models belonging to installed non-base modules (keeps index focused)
_BASE_MODULES = {"base", "web", "bus", "mail", "base_setup", "base_import"}


def _safe_col_name(db_name: str) -> str:
    """ChromaDB collection names: only alphanumeric, underscore, hyphen; 3–63 chars."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in db_name)
    col = f"schema_{safe}"
    return col[:63] if len(col) > 63 else col


class _SchemaStore:
    def __init__(self, db_name: str):
        import chromadb
        from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

        os.makedirs(_DB_PATH, exist_ok=True)
        client = chromadb.PersistentClient(path=_DB_PATH)
        self._col = client.get_or_create_collection(
            name=_safe_col_name(db_name),
            embedding_function=DefaultEmbeddingFunction(),
            metadata={"hnsw:space": "cosine"},
        )
        self.db_name = db_name
        _log.info("SchemaStore ready — db=%s  indexed_models=%d", db_name, self._col.count())

    # ── indexing ──────────────────────────────────────────────────────────────

    def index(self, odoo_client) -> int:
        """Pull all models+fields from Odoo and (re)build the index. Returns model count."""
        _log.info("Fetching Odoo model list for db=%s …", self.db_name)

        models = odoo_client.search_read(
            "ir.model",
            domain=[["transient", "=", False]],
            fields=["model", "name", "info", "modules"],
            limit=3000,
        )

        docs, ids, metas = [], [], []

        for m in models:
            model_name = m.get("model", "")
            if not model_name or model_name in _SKIP_MODELS:
                continue

            label = m.get("name", "")
            info  = (m.get("info") or "").strip()[:300]

            # Fetch field definitions
            try:
                fields = odoo_client.fields_get(model_name, attributes=_FIELD_ATTRS)
            except Exception:
                fields = {}

            lines = [
                f"MODEL: {model_name}",
                f"LABEL: {label}",
            ]
            if info:
                lines.append(f"DESCRIPTION: {info}")
            lines.append("FIELDS:")

            for fname, finfo in sorted(fields.items()):
                ftype  = finfo.get("type", "")
                flabel = finfo.get("string", fname)
                req    = " [required]" if finfo.get("required") else ""
                rel    = f" → {finfo['relation']}" if finfo.get("relation") else ""
                sel    = ""
                if finfo.get("selection"):
                    opts = [f"{k}={v}" for k, v in (finfo["selection"] or [])[:8]]
                    sel  = f" choices=[{', '.join(opts)}]"
                lines.append(f"  {fname} ({ftype}){req}: {flabel}{rel}{sel}")

            text   = "\n".join(lines)
            doc_id = hashlib.md5(model_name.encode()).hexdigest()[:16]
            docs.append(text)
            ids.append(doc_id)
            metas.append({"model": model_name, "label": label})

        if not docs:
            _log.warning("No models found for db=%s — schema index empty", self.db_name)
            return 0

        # Clear existing index then re-add in batches
        try:
            old = self._col.get(include=[])
            if old["ids"]:
                self._col.delete(ids=old["ids"])
        except Exception:
            pass

        batch = 100
        for i in range(0, len(docs), batch):
            self._col.add(
                documents=docs[i : i + batch],
                ids=ids[i : i + batch],
                metadatas=metas[i : i + batch],
            )
            _log.debug("Schema indexed batch %d/%d", i // batch + 1, (len(docs) - 1) // batch + 1)

        _log.info("Schema index complete — %d models for db=%s", len(docs), self.db_name)
        return len(docs)

    # ── search ────────────────────────────────────────────────────────────────

    def get_all_models_summary(self) -> str:
        """Return a compact 'model_name: Label' directory of ALL indexed models."""
        try:
            total = self._col.count()
            if total == 0:
                return ""
            rows = self._col.get(include=["metadatas"])
            lines = []
            for m in rows.get("metadatas", []):
                model = m.get("model", "")
                label = m.get("label", "")
                if model:
                    lines.append(f"  {model}: {label}")
            lines.sort()
            return "\n".join(lines)
        except Exception as _e:
            _log.warning("get_all_models_summary error: %s", _e)
            return ""

    def search(self, query: str, n: int = 12) -> list[dict]:
        total = self._col.count()
        if total == 0:
            return []
        n   = min(n, total)
        res = self._col.query(
            query_texts=[query],
            n_results=n,
            include=["documents", "metadatas", "distances"],
        )
        return [
            {
                "text":  doc,
                "model": meta.get("model", ""),
                "label": meta.get("label", ""),
                "score": round(1.0 - dist, 4),
            }
            for doc, meta, dist in zip(
                res["documents"][0],
                res["metadatas"][0],
                res["distances"][0],
            )
        ]

    def count(self) -> int:
        return self._col.count()


# ── public API ────────────────────────────────────────────────────────────────

def _get_store(db_name: str) -> _SchemaStore:
    if db_name not in _stores:
        _stores[db_name] = _SchemaStore(db_name)
    return _stores[db_name]


def index_schema(odoo_client, db_name: str) -> int:
    """Index (or re-index) all Odoo models for *db_name*. Safe to call at any time."""
    try:
        return _get_store(db_name).index(odoo_client)
    except Exception as e:
        _log.exception("Schema indexing failed for db=%s: %s", db_name, e)
        return 0


def search_schema(query: str, db_name: str, n: int = 12) -> list[dict]:
    """Return top-n matching model/field docs for *query* from the schema index."""
    try:
        return _get_store(db_name).search(query, n)
    except Exception as e:
        _log.warning("Schema search error for db=%s: %s", db_name, e)
        return []


def get_all_models_summary(db_name: str) -> str:
    """Return a compact newline-separated list of 'model_name: Label' for ALL indexed models."""
    try:
        return _get_store(db_name).get_all_models_summary()
    except Exception as e:
        _log.warning("get_all_models_summary error for db=%s: %s", db_name, e)
        return ""


def schema_count(db_name: str) -> int:
    """Return how many models are indexed for *db_name* (0 if not indexed yet)."""
    try:
        return _get_store(db_name).count()
    except Exception:
        return 0
