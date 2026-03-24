"""
server/lib/schema_linker.py
============================
Core schema-linking pipeline.

No dependency on any specific vector DB or embedding provider — those are
injected via the ``Embedder`` and ``VectorBackend`` protocols.

Replicating this at your office
--------------------------------
1. Implement ``VectorBackend`` for your vector DB (pgvector, Pinecone, remote
   ChromaDB, etc.).
2. Implement ``Embedder`` for your embedding service (any OpenAI-compatible
   endpoint, HuggingFace, etc.).
3. Construct ``SchemaLinker(backend, embedder)``.
4. Call ``linker.ingest(column_meanings, kb, schema_text)`` once to populate.
5. Call ``linker.link_schemas(query)`` for every user question.

Example::

    backend  = PgVectorBackend(dsn="postgresql://...")
    embedder = RemoteEmbedder("https://embed.internal/v1", model="text-embed-3")
    linker   = SchemaLinker(backend, embedder)
    linker.ingest(column_meanings, kb, schema_text)
    tables   = linker.link_schemas("SNQI varies across weather conditions")

Algorithm – link_schemas()
---------------------------
1. All table DDLs are pre-embedded (enriched with human-readable column labels
   from alien_column_meaning_base.json so abbreviations like ``weathprofile``
   match queries that say "weather conditions").
2. Build a *hybrid query*: raw query + lexical token boost (exact table/column
   name matches) + KB concept expansion (CamelCase column refs extracted from
   the top-6 matching knowledge-base entries).
3. Embed the hybrid query; compute cosine similarity S against every pre-stored
   schema vector.
4. Convert to cosine distance D = 1 − S.
5. AgglomerativeClustering (ward / euclidean / distance_threshold=0.08) splits
   tables into groups at natural score-gap boundaries.
6. The cluster with the highest mean similarity is the *top cluster*.
7. FK bridge expansion: BFS shortest-path between top-cluster tables adds any
   structurally required JOIN intermediaries (cluster = -1).
   FK outward expansion: FK neighbours of the top cluster with sim ≥ fk_min_sim
   are also added (cluster = -1), catching tables two FK hops away.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable

import numpy as np
from sklearn.cluster import AgglomerativeClustering


# ── Collection name constants ──────────────────────────────────────────────────

COL_MEANINGS = "column_meanings"
COL_KNOWLEDGE = "knowledge_base"
COL_SCHEMAS = "schema_tables"


# ── Abstract interfaces ────────────────────────────────────────────────────────


@runtime_checkable
class Embedder(Protocol):
    """Minimal embedding interface.  Implement this for your embedding service."""

    @property
    def model(self) -> str: ...

    def embed(self, texts: List[str]) -> List[List[float]]: ...


@dataclass
class CollectionResult:
    """Normalised return type for all VectorBackend get/query calls."""

    ids: List[str] = field(default_factory=list)
    documents: List[str] = field(default_factory=list)
    metadatas: List[Dict[str, Any]] = field(default_factory=list)
    embeddings: Optional[List[List[float]]] = None


@runtime_checkable
class VectorBackend(Protocol):
    """
    Minimal vector-store interface.

    Implement this for your target backend.  Example skeleton::

        class PgVectorBackend:
            def upsert(self, collection, ids, documents, metadatas, embeddings): ...
            def query(self, collection, embedding, n_results, *,
                      include_embeddings=False) -> CollectionResult: ...
            def get(self, collection, ids=None, *,
                    include_embeddings=False, limit=None) -> CollectionResult: ...
            def count(self, collection) -> int: ...
            def delete_collection(self, collection) -> None: ...
    """

    def upsert(
        self,
        collection: str,
        ids: List[str],
        documents: List[str],
        metadatas: List[Dict[str, Any]],
        embeddings: List[List[float]],
    ) -> None: ...

    def query(
        self,
        collection: str,
        embedding: List[float],
        n_results: int,
        *,
        include_embeddings: bool = False,
    ) -> CollectionResult: ...

    def get(
        self,
        collection: str,
        ids: Optional[List[str]] = None,
        *,
        include_embeddings: bool = False,
        limit: Optional[int] = None,
    ) -> CollectionResult: ...

    def count(self, collection: str) -> int: ...

    def delete_collection(self, collection: str) -> None: ...


# ── Schema parser (pure, no I/O) ───────────────────────────────────────────────


def parse_schema_tables(schema_text: str) -> Dict[str, Dict[str, Any]]:
    """
    Parse DDL text (e.g. alien_schema.txt) into per-table dicts.

    Returns::

        {
            "observatories": {
                "ddl":       "CREATE TABLE observatories (...);",
                "columns":   "observstation, weathprofile, ...",
                "fk_tables": ["telescopes"],
            },
            ...
        }
    """
    _SKIP = {"primary", "foreign", "unique", "check", "constraint", "create", "table"}
    tables: Dict[str, Dict[str, Any]] = {}

    for block in re.split(r"(?=CREATE TABLE)", schema_text.strip()):
        block = block.strip()
        if not block:
            continue
        m = re.match(r'CREATE TABLE\s+["\']?(\w+)["\']?\s*\(', block, re.IGNORECASE)
        if not m:
            continue
        table_name = m.group(1).lower()

        col_names = [
            tok
            for tok in re.findall(
                r"^\s*([a-z_]\w*)\s+\w", block, re.MULTILINE | re.IGNORECASE
            )
            if tok.lower() not in _SKIP
        ]

        ddl_m = re.search(r"(CREATE TABLE.*?\);)", block, re.DOTALL | re.IGNORECASE)
        ddl = ddl_m.group(1).strip() if ddl_m else block
        fk_tables = re.findall(r"REFERENCES\s+(\w+)\s*\(", ddl, re.IGNORECASE)

        tables[table_name] = {
            "ddl": ddl,
            "columns": ", ".join(col_names),
            "fk_tables": fk_tables,
        }
    return tables


# ── Core linker ────────────────────────────────────────────────────────────────


class SchemaLinker:
    """
    Schema-linking pipeline.  Inject any ``Embedder`` + ``VectorBackend``.

    Typical usage::

        linker = SchemaLinker(backend, embedder)
        linker.ingest(column_meanings, kb, schema_text)
        tables = linker.link_schemas("SNQI varies across weather conditions")
    """

    def __init__(self, backend: VectorBackend, embedder: Embedder) -> None:
        self._backend = backend
        self._embedder = embedder
        # Populated by ingest() / _load_cached_metadata()
        self._schema_metas: List[Dict[str, Any]] = []
        self._fk_adjacency: Dict[str, set] = defaultdict(set)
        self._load_cached_metadata()

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def _load_cached_metadata(self) -> None:
        """Refresh in-memory schema metadata + FK graph from the backend."""
        if self._backend.count(COL_SCHEMAS) > 0:
            result = self._backend.get(COL_SCHEMAS)
            self._schema_metas = result.metadatas
            self._build_fk_adjacency()

    def _build_fk_adjacency(self) -> None:
        self._fk_adjacency = defaultdict(set)
        for meta in self._schema_metas:
            tbl = meta["table"]
            for ref in meta.get("fk_tables", "").split(","):
                ref = ref.strip()
                if ref:
                    self._fk_adjacency[tbl].add(ref)
                    self._fk_adjacency[ref].add(tbl)

    def ingest(
        self,
        column_meanings: Dict[str, str],
        kb: List[Dict[str, Any]],
        schema_text: str = "",
        force_reingest: bool = False,
    ) -> None:
        """
        Embed and store all source data.  Idempotent — skips each collection
        if it already has data (unless ``force_reingest=True``).
        """
        if force_reingest:
            for col in (COL_MEANINGS, COL_KNOWLEDGE, COL_SCHEMAS):
                self._backend.delete_collection(col)

        if self._backend.count(COL_MEANINGS) == 0:
            self._ingest_column_meanings(column_meanings)

        if self._backend.count(COL_KNOWLEDGE) == 0:
            self._ingest_kb(kb)

        if self._backend.count(COL_SCHEMAS) == 0 and schema_text:
            parsed = parse_schema_tables(schema_text)
            self._ingest_schema_tables(parsed, column_meanings)
        elif self._backend.count(COL_SCHEMAS) > 0 and schema_text:
            # Auto-upgrade: re-ingest if stored metadata is missing fk_tables
            sample = self._backend.get(COL_SCHEMAS, limit=1)
            if sample.metadatas and "fk_tables" not in sample.metadatas[0]:
                self._backend.delete_collection(COL_SCHEMAS)
                parsed = parse_schema_tables(schema_text)
                self._ingest_schema_tables(parsed, column_meanings)

        self._load_cached_metadata()

    # ── Ingestion helpers ──────────────────────────────────────────────────────

    def _ingest_column_meanings(self, meanings: Dict[str, str]) -> None:
        if not meanings:
            return
        docs, ids, metas = [], [], []
        for key, description in meanings.items():
            parts = key.split("|")
            docs.append(f"{key}: {description}")
            ids.append(key)
            metas.append(
                {
                    "key": key,
                    "table": parts[1] if len(parts) > 2 else "",
                    "column": parts[2] if len(parts) > 2 else "",
                }
            )
        self._backend.upsert(
            COL_MEANINGS,
            ids,
            docs,
            metas,
            embeddings=self._embedder.embed(docs),
        )

    def _ingest_kb(self, kb: List[Dict[str, Any]]) -> None:
        if not kb:
            return
        docs, ids, metas = [], [], []
        for entry in kb:
            name = entry.get("knowledge", "")
            text = (
                f"{name}. "
                f"{entry.get('description', '')} "
                f"{entry.get('definition', '')}"
            ).strip()
            docs.append(text)
            ids.append(str(entry.get("id", len(ids))))
            metas.append(
                {
                    "knowledge": name,
                    "type": entry.get("type", ""),
                    "description": entry.get("description", ""),
                    "definition": entry.get("definition", ""),
                }
            )
        self._backend.upsert(
            COL_KNOWLEDGE,
            ids,
            docs,
            metas,
            embeddings=self._embedder.embed(docs),
        )

    def _ingest_schema_tables(
        self,
        tables: Dict[str, Dict[str, Any]],
        meanings: Dict[str, str],
    ) -> None:
        """
        One document per table, enriched with human-readable column labels.

        E.g. ``weathprofile (Weather Profile)`` matches "weather conditions"
        far better than the raw abbreviation alone.
        """
        if not tables:
            return

        # Build label lookup: {table_lower: {col_lower: "Human Readable Name"}}
        label_lookup: Dict[str, Dict[str, str]] = defaultdict(dict)
        for key, desc in meanings.items():
            parts = key.split("|")
            if len(parts) == 3:
                tbl_key, col_key = parts[1].lower(), parts[2].lower()
                m = re.search(r"Full name:\s*'([^']+)'", desc)
                if m:
                    label_lookup[tbl_key][col_key] = m.group(1)

        docs, ids, metas = [], [], []
        for table_name, info in tables.items():
            tbl_lower = table_name.lower()
            raw_cols = [c.strip() for c in info["columns"].split(",") if c.strip()]
            enriched = [
                (
                    f"{col} ({label_lookup[tbl_lower][col.lower()]})"
                    if col.lower() in label_lookup.get(tbl_lower, {})
                    else col
                )
                for col in raw_cols
            ]
            doc = (
                f"Table: {table_name}\n"
                f"Columns: {', '.join(enriched)}\n\n"
                f"{info['ddl']}"
            )
            docs.append(doc)
            ids.append(table_name)
            metas.append(
                {
                    "table": table_name,
                    "columns": info["columns"],  # raw cols for keyword-token matching
                    "ddl": info["ddl"],
                    "fk_tables": ",".join(info.get("fk_tables", [])),
                }
            )

        self._backend.upsert(
            COL_SCHEMAS,
            ids,
            docs,
            metas,
            embeddings=self._embedder.embed(docs),
        )

    # ── Hybrid query builder ───────────────────────────────────────────────────

    def _build_hybrid_query(self, query: str) -> str:
        """
        Augment the raw query with two boost sources.

        **Lexical boost** — any table/column name token found verbatim in the
        query is appended to up-weight exact-match signals.

        **KB concept expansion** — CamelCase column refs extracted from the
        definitions of the top-6 matching KB entries (e.g. ``SnrRatio``,
        ``WeathProfile``) are appended so the embedding can match the right
        columns even when the query only uses high-level terms like "SNQI" or
        "weather conditions".
        """
        tokens = set(re.split(r"\W+", query.lower()))
        boosts: List[str] = []

        # Lexical: table / raw-column name overlap
        for meta in self._schema_metas:
            table = meta.get("table", "")
            if table.lower() in tokens:
                boosts.append(table)
            for col in meta.get("columns", "").split(","):
                col = col.strip()
                if col and col.lower() in tokens:
                    boosts.append(col)

        # KB concept expansion
        if self._backend.count(COL_KNOWLEDGE) > 0:
            q_emb = self._embedder.embed([query])[0]
            kb_res = self._backend.query(COL_KNOWLEDGE, q_emb, n_results=6)
            for kb_meta in kb_res.metadatas:
                definition = kb_meta.get("definition", "")
                col_refs = re.findall(r"\b[A-Z][a-z]+(?:[A-Z][a-z]*)+\b", definition)
                boosts.extend(col_refs[:8])

        return (query + " " + " ".join(boosts)).strip() if boosts else query

    # ── Retrieval ──────────────────────────────────────────────────────────────

    def search_column_meanings(
        self, query: str, top_k: int = 10
    ) -> List[Tuple[Dict, str]]:
        """Return top-k most relevant ``(metadata, document)`` pairs."""
        n = min(top_k, self._backend.count(COL_MEANINGS))
        if n == 0:
            return []
        q_emb = self._embedder.embed([query])[0]
        result = self._backend.query(COL_MEANINGS, q_emb, n_results=n)
        return list(zip(result.metadatas, result.documents))

    def search_knowledge(self, query: str, top_k: int = 5) -> List[Dict[str, str]]:
        """Return top-k most relevant knowledge entry metadatas."""
        n = min(top_k, self._backend.count(COL_KNOWLEDGE))
        if n == 0:
            return []
        q_emb = self._embedder.embed([query])[0]
        result = self._backend.query(COL_KNOWLEDGE, q_emb, n_results=n)
        return result.metadatas

    # ── FK expansion ──────────────────────────────────────────────────────────

    def _fk_bridge_tables(self, selected: List[str]) -> List[str]:
        """
        BFS shortest-path FK bridge between every pair of selected tables.

        E.g. ``signals`` + ``observatories`` → adds ``telescopes`` as the
        JOIN intermediary even though the query never mentioned it.
        """
        if len(selected) < 2 or not self._fk_adjacency:
            return selected
        all_tables: set = set(selected)
        for i, src in enumerate(selected):
            for dst in selected[i + 1 :]:
                if dst in self._fk_adjacency.get(src, set()):
                    continue  # directly connected — no bridge needed
                queue: List[List[str]] = [[src]]
                visited: set = {src}
                found = False
                while queue and not found:
                    path = queue.pop(0)
                    for nb in self._fk_adjacency.get(path[-1], set()):
                        if nb not in visited:
                            new_path = path + [nb]
                            if nb == dst:
                                all_tables.update(new_path)
                                found = True
                                break
                            visited.add(nb)
                            queue.append(new_path)
        return list(all_tables)

    # ── Main pipeline ─────────────────────────────────────────────────────────

    def link_schemas(
        self,
        query: str,
        distance_threshold: float = 0.08,
        fk_min_sim: float = 0.40,
        fk_expand_hops: int = 2,
    ) -> List[Dict[str, Any]]:
        """
        Select the most relevant tables for *query*.

        Returns a list of dicts, sorted by descending similarity::

            [
                {
                    "table":      "signals",
                    "columns":    "signalregistry, timemark, ...",
                    "ddl":        "CREATE TABLE ...",
                    "similarity": 0.53,
                    "distance":   0.47,
                    "cluster":    0,       # top cluster
                },
                {
                    "table":      "telescopes",
                    ...
                    "cluster":    -1,      # FK bridge (structurally required)
                },
            ]

        Parameters
        ----------
        distance_threshold
            AgglomerativeClustering distance_threshold.  Increase to merge
            more tables into the top cluster; decrease to be more selective.
        fk_min_sim
            Minimum similarity a FK neighbour must have to be added as a
            bridge via outward expansion (Step 7.6).
        fk_expand_hops
            How many FK hops outward to traverse during outward expansion.
        """
        n_tables = self._backend.count(COL_SCHEMAS)
        if n_tables == 0:
            return []

        # ── Step 2: hybrid query ───────────────────────────────────────────────
        hybrid_q = self._build_hybrid_query(query)
        q_emb = np.array(self._embedder.embed([hybrid_q])[0], dtype=np.float64)
        q_norm = np.linalg.norm(q_emb)
        if q_norm > 0:
            q_emb /= q_norm

        # ── Step 3: cosine similarity ─────────────────────────────────────────
        all_data = self._backend.get(COL_SCHEMAS, include_embeddings=True)
        embs = np.array(all_data.embeddings, dtype=np.float64)
        embs_norm = embs / np.clip(
            np.linalg.norm(embs, axis=1, keepdims=True), 1e-12, None
        )
        sims: np.ndarray = embs_norm @ q_emb  # shape (n_tables,)

        order = np.argsort(-sims)
        sims_sorted = sims[order]
        meta_sorted = [all_data.metadatas[i] for i in order]

        # ── Step 4: cosine distances ──────────────────────────────────────────
        distances = 1.0 - sims_sorted

        # ── Step 5: agglomerative clustering ─────────────────────────────────
        labels: np.ndarray = AgglomerativeClustering(
            n_clusters=None,
            metric="euclidean",
            linkage="ward",
            distance_threshold=distance_threshold,
        ).fit_predict(distances.reshape(-1, 1))

        # ── Steps 6 & 7: pick cluster with highest mean similarity ────────────
        cluster_sims: Dict[int, List[float]] = defaultdict(list)
        for i, lbl in enumerate(labels.tolist()):
            cluster_sims[lbl].append(float(sims_sorted[i]))
        top_label = max(cluster_sims, key=lambda l: float(np.mean(cluster_sims[l])))

        results = [
            {
                "table": meta_sorted[i]["table"],
                "columns": meta_sorted[i]["columns"],
                "ddl": meta_sorted[i]["ddl"],
                "similarity": float(sims_sorted[i]),
                "distance": float(distances[i]),
                "cluster": int(labels[i]),
            }
            for i in range(len(labels))
            if labels[i] == top_label
        ]

        # ── Step 7.5: BFS bridge (shortest JOIN path between selected tables) ──
        selected_names = [r["table"] for r in results]
        bridged = self._fk_bridge_tables(selected_names)
        bridge_only = set(bridged) - set(selected_names)
        if bridge_only:
            sim_by_table = {
                meta_sorted[i]["table"]: (float(sims_sorted[i]), float(distances[i]))
                for i in range(len(meta_sorted))
            }
            meta_by_table = {m["table"]: m for m in self._schema_metas}
            for tbl in bridge_only:
                m = meta_by_table.get(tbl, {})
                sim, dist = sim_by_table.get(tbl, (0.0, 1.0))
                results.append(
                    {
                        "table": tbl,
                        "columns": m.get("columns", ""),
                        "ddl": m.get("ddl", ""),
                        "similarity": sim,
                        "distance": dist,
                        "cluster": -1,
                    }
                )

        # ── Step 7.6: FK outward expansion (FK neighbours above sim floor) ────
        if self._fk_adjacency and fk_min_sim > 0:
            sim_all = {
                meta_sorted[i]["table"]: float(sims_sorted[i])
                for i in range(len(meta_sorted))
            }
            meta_by_table = {m["table"]: m for m in self._schema_metas}
            already = {r["table"] for r in results}
            frontier = set(selected_names)
            for _ in range(fk_expand_hops):
                next_frontier: set = set()
                for tbl in frontier:
                    for nb in self._fk_adjacency.get(tbl, set()):
                        if nb not in already:
                            nb_sim = sim_all.get(nb, 0.0)
                            if nb_sim >= fk_min_sim:
                                m = meta_by_table.get(nb, {})
                                results.append(
                                    {
                                        "table": nb,
                                        "columns": m.get("columns", ""),
                                        "ddl": m.get("ddl", ""),
                                        "similarity": nb_sim,
                                        "distance": 1.0 - nb_sim,
                                        "cluster": -1,
                                    }
                                )
                                already.add(nb)
                                next_frontier.add(nb)
                frontier = next_frontier

        return sorted(results, key=lambda x: -x["similarity"])
