"""
RAG — Retrieval-Augmented Generation for company knowledge base.
Supports two embedding backends:
  - Ollama (USE_OLLAMA_EMBED=true)  — local, free, private (recommended)
  - ChromaDB default ONNX           — downloads ~50 MB from HuggingFace on first run

DeepSeek is always used for LLM reasoning regardless of embedding choice.
Supports PDF, plain text, and CSV documents.
"""
import hashlib
import json
import logging
import os
import re
import urllib.request
from pathlib import Path

_log = logging.getLogger(__name__)

_DB_PATH       = str(Path(__file__).parent / "chroma_db")
_CHUNK_SIZE    = 800
_CHUNK_OVERLAP = 100

_store = None


class OllamaEmbeddingFunction:
    """ChromaDB-compatible embedding function that calls a local Ollama server."""

    def __init__(self, ollama_url: str, model: str):
        self._url   = ollama_url.rstrip("/") + "/api/embeddings"
        self._model = model
        _log.info("Ollama embedding function ready — model: %s  url: %s", model, self._url)

    def name(self) -> str:
        return f"ollama-{self._model}"

    def __call__(self, input: list) -> list:
        embeddings = []
        for text in input:
            payload = json.dumps({"model": self._model, "prompt": text}).encode()
            req = urllib.request.Request(
                self._url, data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read())
            embeddings.append(result["embedding"])
        return embeddings

    def embed_documents(self, input: list) -> list:
        return self(input)

    def embed_query(self, input) -> list:
        if isinstance(input, str):
            input = [input]
        return self(input)


def _get_store():
    global _store
    if _store is None:
        _store = _RAGStore()
    return _store


class _RAGStore:
    def __init__(self):
        import sys
        try:
            import pysqlite3
            sys.modules["sqlite3"] = pysqlite3
        except ImportError:
            pass  # system sqlite3 may be recent enough; chromadb will raise if not
        import chromadb
        os.makedirs(_DB_PATH, exist_ok=True)
        self._client = chromadb.PersistentClient(path=_DB_PATH)

        # Choose embedding backend
        use_ollama = os.getenv("USE_OLLAMA_EMBED", "false").lower() in ("1", "true", "yes")
        if use_ollama:
            ollama_url  = os.getenv("OLLAMA_URL", "http://localhost:11434")
            embed_model = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")
            # Verify Ollama is reachable before committing to it
            if self._ollama_reachable(ollama_url, embed_model):
                self._ef      = OllamaEmbeddingFunction(ollama_url, embed_model)
                self._backend = f"ollama:{embed_model}"
            else:
                _log.warning(
                    "USE_OLLAMA_EMBED=true but Ollama is not reachable at %s. "
                    "Falling back to ChromaDB ONNX embedder. "
                    "Run: ollama pull %s", ollama_url, embed_model
                )
                from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
                self._ef      = DefaultEmbeddingFunction()
                self._backend = "chromadb-onnx (ollama fallback)"
        else:
            from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
            self._ef      = DefaultEmbeddingFunction()
            self._backend = "chromadb-onnx"

        # Use a separate collection per embedding backend to avoid dimension conflicts
        col_name = "odoo_docs_ollama" if use_ollama else "odoo_docs"
        self._col = self._client.get_or_create_collection(
            name=col_name,
            embedding_function=self._ef,
            metadata={"hnsw:space": "cosine"},
        )
        _log.info("RAGStore ready — backend: %s  chunks: %d",
                  self._backend, self._col.count())

    @staticmethod
    def _ollama_reachable(ollama_url: str, model: str) -> bool:
        """Quick check: can we get an embedding from Ollama right now?"""
        try:
            url     = ollama_url.rstrip("/") + "/api/embeddings"
            payload = json.dumps({"model": model, "prompt": "test"}).encode()
            req     = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                result = json.loads(resp.read())
            return bool(result.get("embedding"))
        except Exception:
            return False

    def add_document(self, filename: str, text: str) -> dict:
        if not text.strip():
            return {"error": "Document is empty"}
        doc_id = hashlib.md5((filename + text[:200]).encode()).hexdigest()[:16]
        self._drop(doc_id)
        chunks = _chunk(text, _CHUNK_SIZE, _CHUNK_OVERLAP)
        if not chunks:
            return {"error": "No text could be extracted"}
        ids  = [f"{doc_id}__{i}" for i in range(len(chunks))]
        meta = [{"doc_id": doc_id, "filename": filename, "chunk_index": i}
                for i in range(len(chunks))]
        self._col.add(documents=chunks, ids=ids, metadatas=meta)
        _log.info("Indexed %d chunks from '%s' (doc_id=%s)", len(chunks), filename, doc_id)
        return {"doc_id": doc_id, "filename": filename, "chunks": len(chunks)}

    def search(self, query: str, n: int = 5,
               min_score: float = 0.30) -> list:
        total = self._col.count()
        if total == 0:
            return []
        # Fetch more candidates, then re-rank and filter by score
        fetch_n = min(max(n * 3, 10), total)
        res = self._col.query(
            query_texts=[query], n_results=fetch_n,
            include=["documents", "metadatas", "distances"],
        )
        # Build scored list
        candidates = [
            {
                "text":     doc,
                "filename": m.get("filename", ""),
                "doc_id":   m.get("doc_id", ""),
                "chunk_index": m.get("chunk_index", 0),
                "score":    round(1.0 - dist, 4),
            }
            for doc, m, dist in zip(
                res["documents"][0],
                res["metadatas"][0],
                res["distances"][0],
            )
        ]
        # Keyword boost — reward chunks that contain query words
        query_words = set(query.lower().split())
        for c in candidates:
            words_in_chunk = set(c["text"].lower().split())
            overlap = len(query_words & words_in_chunk)
            c["score"] = round(c["score"] + overlap * 0.02, 4)
        # Filter by minimum relevance score, sort, take top-n
        filtered = [c for c in candidates if c["score"] >= min_score]
        filtered.sort(key=lambda x: x["score"], reverse=True)
        return filtered[:n]

    def list_docs(self) -> list:
        if self._col.count() == 0:
            return []
        rows = self._col.get(include=["metadatas"])
        seen = {}
        for m in rows["metadatas"]:
            did = m.get("doc_id", "")
            if did not in seen:
                seen[did] = {"doc_id": did, "filename": m.get("filename", ""), "chunks": 0}
            seen[did]["chunks"] += 1
        return list(seen.values())

    def delete(self, doc_id: str) -> int:
        return self._drop(doc_id)

    def _drop(self, doc_id: str) -> int:
        try:
            res = self._col.get(where={"doc_id": doc_id})
            ids = res.get("ids") or []
            if ids:
                self._col.delete(ids=ids)
            return len(ids)
        except Exception:
            return 0


def _chunk(text: str, size: int, overlap: int) -> list:
    text = re.sub(r'\n{3,}', '\n\n', text.strip())
    if not text:
        return []
    if len(text) <= size:
        return [text]
    out, start = [], 0
    while start < len(text):
        end = start + size
        if end >= len(text):
            out.append(text[start:])
            break
        cut = text.rfind('. ', start + size // 2, end)
        if cut == -1:
            cut = text.rfind('\n', start + size // 2, end)
        if cut == -1:
            cut = end
        else:
            cut += 1
        out.append(text[start:cut].strip())
        start = max(start + 1, cut - overlap)
    return [c for c in out if c.strip()]


def pdf_to_text(raw: bytes) -> str:
    import io
    try:
        import pypdf
    except ImportError:
        raise ImportError("pypdf not installed — run: pip install pypdf")
    reader = pypdf.PdfReader(io.BytesIO(raw))
    pages  = [p.extract_text() or "" for p in reader.pages]
    return "\n\n".join(t for t in pages if t.strip())


# ── Public API used by tools.py and server.py ─────────────────────────────────

def search(query: str, n_results: int = 5) -> dict:
    try:
        hits = _get_store().search(query, n_results)
        if not hits:
            return {
                "found": 0, "results": [],
                "note": "Knowledge base is empty. Upload documents at /rag/documents.",
            }
        return {"found": len(hits), "results": hits}
    except Exception as e:
        _log.exception("RAG search error")
        return {"error": str(e)}


def add_document(filename: str, text: str) -> dict:
    try:
        return _get_store().add_document(filename, text)
    except Exception as e:
        _log.exception("RAG add_document error")
        return {"error": str(e)}


def list_documents() -> list:
    try:
        return _get_store().list_docs()
    except Exception as e:
        _log.exception("RAG list_documents error")
        return []


def delete_document(doc_id: str) -> dict:
    try:
        n = _get_store().delete(doc_id)
        return {"deleted_chunks": n, "doc_id": doc_id}
    except Exception as e:
        _log.exception("RAG delete error")
        return {"error": str(e)}
