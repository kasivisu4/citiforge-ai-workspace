"""
server/lib/vectorstore.py
==========================
Environment-specific wiring: LM Studio / Ollama embedder + ChromaDB backend.

The algorithm lives entirely in server/lib/schema_linker.py.
This file only contains the adapters for THIS environment.

Swapping backends at your office
----------------------------------
Implement VectorBackend + Embedder from schema_linker.py, then:

    from server.lib.schema_linker import SchemaLinker
    linker = SchemaLinker(YourBackend(...), YourEmbedder(...))
    linker.ingest(column_meanings, kb, schema_text)
    tables = linker.link_schemas("your query")

Configure the embedding endpoint via env vars:
    LMSTUDIO_EMBED_BASE_URL=http://127.0.0.1:11434/v1
    LMSTUDIO_EMBED_MODEL=text-embedding-qwen3-embedding-8b
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import chromadb

from server.config import LMSTUDIO_EMBED_BASE_URL, LMSTUDIO_EMBED_MODEL
from server.lib.schema_linker import (
    SchemaLinker,
    VectorBackend,
    CollectionResult,
    COL_MEANINGS,
    COL_KNOWLEDGE,
    COL_SCHEMAS,
    parse_schema_tables,
)

# Legacy alias so existing "from vectorstore import _parse_schema_tables" still works
_parse_schema_tables = parse_schema_tables

__all__ = [
    "SchemaLinker", "CollectionResult",
    "COL_MEANINGS", "COL_KNOWLEDGE", "COL_SCHEMAS",
    "LMStudioEmbedder", "ChromaBackend", "SchemaVectorStore",
    "_CHROMA_DIR", "_parse_schema_tables",
]

_CHROMA_DIR = Path(__file__).resolve().parent.parent / "data" / "chroma_db"
_SENTINEL   = ".embed_model"


# ── Embedder ───────────────────────────────────────────────────────────────────

class LMStudioEmbedder:
    """
    Embedder backed by any OpenAI-compatible /v1/embeddings endpoint.
    Works with LM Studio (port 1234), Ollama (port 11434), or any compatible
    server.

    Configure via env vars:
        LMSTUDIO_EMBED_BASE_URL=http://127.0.0.1:11434/v1
        LMSTUDIO_EMBED_MODEL=text-embedding-qwen3-embedding-8b
    """

    def __init__(
        self,
        base_url:   str = LMSTUDIO_EMBED_BASE_URL,
        model:      str = LMSTUDIO_EMBED_MODEL,
        batch_size: int = 32,
    ) -> None:
        from openai import OpenAI
        self._client     = OpenAI(base_url=base_url, api_key="lm-studio")
        self._model      = model
        self._batch_size = batch_size
        self._base_url   = base_url

    @property
    def model(self) -> str:
        return self._model

    def embed(self, texts: List[str]) -> List[List[float]]:
        from openai import APIConnectionError
        results: List[List[float]] = []
        for i in range(0, len(texts), self._batch_size):
            batch = list(texts[i : i + self._batch_size])
            try:
                resp = self._client.embeddings.create(model=self._model, input=batch)
            except APIConnectionError as exc:
                raise RuntimeError(
                    f"\n\nCannot reach embedding server at {self._base_url!r}.\n"
                    f"  Model: {self._model!r}\n"
                    "  Make sure the server is running and the model is loaded.\n"
                ) from exc
            resp.data.sort(key=lambda e: e.index)
            results.extend([e.embedding for e in resp.data])
        return results


# ── ChromaDB backend ──────────────────────────────────────────────────────────

class ChromaBackend:
    """
    VectorBackend implementation wrapping any ChromaDB client.

    Accepts a local PersistentClient or a remote HttpClient:
        ChromaBackend(chromadb.PersistentClient("/path/to/chroma_db"))
        ChromaBackend(chromadb.HttpClient(host="chroma.internal", port=8000))

    Embeddings are always passed explicitly so this backend is fully
    decoupled from the embedding provider.
    """

    def __init__(self, client: chromadb.Client) -> None:
        self._client = client
        self._cols:  Dict[str, Any] = {}

    def _col(self, name: str) -> Any:
        if name not in self._cols:
            self._cols[name] = self._client.get_or_create_collection(name)
        return self._cols[name]

    def upsert(
        self,
        collection: str,
        ids:        List[str],
        documents:  List[str],
        metadatas:  List[Dict[str, Any]],
        embeddings: List[List[float]],
    ) -> None:
        self._col(collection).upsert(
            ids=ids, documents=documents,
            metadatas=metadatas, embeddings=embeddings,
        )

    def query(
        self,
        collection:         str,
        embedding:          List[float],
        n_results:          int,
        *,
        include_embeddings: bool = False,
    ) -> CollectionResult:
        include = ["metadatas", "documents"]
        if include_embeddings:
            include.append("embeddings")
        res = self._col(collection).query(
            query_embeddings=[embedding],
            n_results=n_results,
            include=include,
        )
        return CollectionResult(
            ids       = res["ids"][0],
            documents = res["documents"][0],
            metadatas = res["metadatas"][0],
            embeddings = res["embeddings"][0] if include_embeddings else None,
        )

    def get(
        self,
        collection:         str,
        ids:                Optional[List[str]] = None,
        *,
        include_embeddings: bool         = False,
        limit:              Optional[int] = None,
    ) -> CollectionResult:
        include = ["metadatas", "documents"]
        if include_embeddings:
            include.append("embeddings")
        kwargs: Dict[str, Any] = {"include": include}
        if ids is not None:
            kwargs["ids"] = ids
        if limit is not None:
            kwargs["limit"] = limit
        res = self._col(collection).get(**kwargs)
        return CollectionResult(
            ids       = res["ids"],
            documents = res["documents"],
            metadatas = res["metadatas"],
            embeddings = res.get("embeddings") if include_embeddings else None,
        )

    def count(self, collection: str) -> int:
        try:
            return self._col(collection).count()
        except Exception:
            return 0

    def delete_collection(self, collection: str) -> None:
        self._cols.pop(collection, None)
        try:
            self._client.delete_collection(collection)
        except Exception:
            pass


# ── SchemaVectorStore — backward-compatible class ─────────────────────────────

class SchemaVectorStore(SchemaLinker):
    """
    Drop-in replacement for the original SchemaVectorStore class.

    Wires LMStudioEmbedder + local ChromaBackend and delegates everything
    to SchemaLinker.  Existing callers (tools.py, test scripts) are unaffected.
    """

    def __init__(
        self,
        column_meanings: Dict[str, str],
        kb:              List[Dict[str, Any]],
        schema_text:     str  = "",
        force_reingest:  bool = False,
        persist_dir:     Path = _CHROMA_DIR,
        embed_base_url:  str  = LMSTUDIO_EMBED_BASE_URL,
        embed_model:     str  = LMSTUDIO_EMBED_MODEL,
    ) -> None:
        persist_dir.mkdir(parents=True, exist_ok=True)

        embedder = LMStudioEmbedder(base_url=embed_base_url, model=embed_model)

        # Sentinel: auto-wipe when embedding model changes so vectors are never
        # mixed across incompatible embedding spaces.
        sentinel     = persist_dir / _SENTINEL
        stored_model = (
            sentinel.read_text(encoding="utf-8").strip() if sentinel.exists() else ""
        )
        if stored_model and stored_model != embed_model:
            print(
                f"[vectorstore] Embedding model changed "
                f"({stored_model!r} -> {embed_model!r}). Re-ingesting all collections."
            )
            force_reingest = True
        sentinel.write_text(embed_model, encoding="utf-8")

        backend = ChromaBackend(chromadb.PersistentClient(path=str(persist_dir)))

        super().__init__(backend, embedder)
        self.ingest(column_meanings, kb, schema_text, force_reingest=force_reingest)
