"""
server/lib/tools.py – LangGraph / LangChain tool definitions.

All tools used by the data-analysis ReAct agent live here.
Bind them to the LLM with:

    from server.lib.tools import HITL_TOOLS, DB_TOOLS, ALL_TOOLS
    llm_with_tools = llm.bind_tools(ALL_TOOLS)

DB tools require a ``DBToolContext`` injected via LangGraph's RunnableConfig:

    config = {"configurable": {"db_context": DBToolContext(...)}}
    agent.invoke({"messages": [...]}, config=config)

Each tool's Pydantic args_schema is validated automatically by LangGraph
before the graph node runs, so no manual input parsing is needed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from server.db.base import DBClient
from server.lib.vectorstore import SchemaVectorStore
from server.models.data_analysis import HITLFieldInput, HITLOptionInput


# ── DB tool context ─────────────────────────────────────────────────────────────


# Absolute path to server/data/ – resolved once at import time.
_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@dataclass
class DBToolContext:
    """
    Holds all resources needed by the DB tools for one analysis session.

    Use the factory for the default alien dataset:

        ctx = DBToolContext.from_data_dir(db=PostgresClient(dsn="..."))
        config = {"configurable": {"db_context": ctx}}
        agent.invoke({"messages": [...]}, config=config)

    Or supply explicit paths for a different dataset:

        ctx = DBToolContext(
            db=PostgresClient(dsn="..."),
            schema_path="/path/to/schema.txt",
            column_meanings_path="/path/to/column_meanings.json",
            kb_path="/path/to/kb.jsonl",
        )

    File locations (default):
        server/data/alien_schema.txt
        server/data/alien_column_meaning_base.json
        server/data/alien_kb.jsonl
    """

    db: DBClient
    schema_path: str
    column_meanings_path: str
    kb_path: str

    @classmethod
    def from_data_dir(
        cls,
        db: DBClient,
        data_dir: Path = _DATA_DIR,
    ) -> "DBToolContext":
        """Build a context pointing at the files in ``server/data/``."""
        return cls(
            db=db,
            schema_path=str(data_dir / "alien_schema.txt"),
            column_meanings_path=str(data_dir / "alien_column_meaning_base.json"),
            kb_path=str(data_dir / "alien_kb.jsonl"),
        )

    # ── Cached file content (populated on first read) ─────────────────────
    _schema: Optional[str] = None
    _column_meanings: Optional[Dict[str, str]] = None
    _kb: Optional[List[Dict[str, Any]]] = None
    _vector_store: Optional[SchemaVectorStore] = None

    def schema(self) -> str:
        if self._schema is None:
            self._schema = Path(self.schema_path).read_text(encoding="utf-8")
        return self._schema

    def column_meanings(self) -> Dict[str, str]:
        if self._column_meanings is None:
            self._column_meanings = json.loads(
                Path(self.column_meanings_path).read_text(encoding="utf-8")
            )
        return self._column_meanings

    def kb(self) -> List[Dict[str, Any]]:
        if self._kb is None:
            self._kb = [
                json.loads(line)
                for line in Path(self.kb_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        return self._kb

    def vector_store(self) -> SchemaVectorStore:
        """Lazily build and cache the vector store from column meanings, KB, and schema."""
        if self._vector_store is None:
            self._vector_store = SchemaVectorStore(
                column_meanings=self.column_meanings(),
                kb=self.kb(),
                schema_text=self.schema(),
            )
        return self._vector_store


def _get_ctx(config: RunnableConfig) -> DBToolContext:
    """Extract DBToolContext from LangGraph's RunnableConfig."""
    ctx = (config.get("configurable") or {}).get("db_context")
    if ctx is None:
        raise RuntimeError(
            "DBToolContext not found in config['configurable']['db_context']. "
            "Pass it when invoking the agent."
        )
    return ctx


# ── HITL tools (User interaction → rendered as frontend widgets) ──────────────


class AskArgs(BaseModel):
    question: str = Field(
        ...,
        description="Single clarifying question shown as the HITL title/message.",
    )
    hitl_type: Literal["binary", "options", "form"] = Field(
        ...,
        description=(
            "'binary' for yes/no, "
            "'options' for a labelled list, "
            "'form' for typed input fields."
        ),
    )
    hitl_options: Optional[List[HITLOptionInput]] = Field(
        None,
        description="Choices to display for 'binary' or 'options' widgets.",
    )
    hitl_fields: Optional[List[HITLFieldInput]] = Field(
        None,
        description="Form fields to display for 'form' widgets.",
    )


class SubmitArgs(BaseModel):
    sql: str = Field(
        ...,
        description="Final SQL query presented to the user for approval.",
    )


@tool(args_schema=AskArgs)
def ask(
    question: str,
    hitl_type: Literal["binary", "options", "form"],
    hitl_options: Optional[List[HITLOptionInput]] = None,
    hitl_fields: Optional[List[HITLFieldInput]] = None,
) -> Dict[str, Any]:
    """
    Ask the user a clarifying question via a HITL frontend widget.

    Use this when the user's question is ambiguous and you need more context
    before writing SQL. Ask ONLY ONE question per turn to conserve patience.
    Patience cost: 2.
    """
    # The graph node intercepts this call and suspends execution to await
    # the human's response via the frontend HITL widget.
    return {
        "question": question,
        "hitl_type": hitl_type,
        "hitl_options": [o.model_dump() for o in hitl_options] if hitl_options else [],
        "hitl_fields": [f.model_dump() for f in hitl_fields] if hitl_fields else [],
    }


@tool(args_schema=SubmitArgs)
def submit(sql: str) -> Dict[str, Any]:
    """
    Submit the final SQL query to terminate the session.

    Call this when you are confident the SQL is correct.  The session ends
    immediately — no user confirmation is required.
    Patience cost: 3.
    """
    return {"sql": sql}


# ── DB / Environment tools ────────────────────────────────────────────────────


class ExecuteArgs(BaseModel):
    sql: str = Field(
        ...,
        description=(
            "PSQL command(s) to execute. Multiple statements may be separated by "
            "semicolons. Must be a single string."
        ),
    )


class SearchColumnMeaningsArgs(BaseModel):
    query: str = Field(
        ...,
        description="Natural-language description of the columns you are looking for.",
    )
    top_k: int = Field(
        10,
        ge=1,
        le=50,
        description="Maximum number of column-meaning results to return (default 10).",
    )


class GetColumnMeaningArgs(BaseModel):
    table_name: str = Field(..., description="Name of the table that owns the column.")
    column_name: str = Field(..., description="Name of the column to look up.")


class SearchKnowledgeArgs(BaseModel):
    query: str = Field(
        ...,
        description="Natural-language description of the concept or formula you need.",
    )
    top_k: int = Field(
        5,
        ge=1,
        le=30,
        description="Maximum number of knowledge results to return (default 5).",
    )


class GetKnowledgeDefinitionArgs(BaseModel):
    knowledge_name: str = Field(
        ..., description="Name of the external knowledge item to retrieve."
    )


class LinkSchemasArgs(BaseModel):
    query: str = Field(
        ...,
        description="The user's natural-language question to find relevant tables for.",
    )
    distance_threshold: float = Field(
        0.08,
        ge=0.01,
        le=1.0,
        description=(
            "Agglomerative clustering distance threshold that controls how broadly "
            "the top cluster is defined. Lower = tighter (fewer tables). Default 0.08."
        ),
    )


@tool(args_schema=ExecuteArgs)
def execute(sql: str, config: RunnableConfig) -> str:
    """
    Execute one or more PSQL statements against the configured PostgreSQL database.

    Returns the fetched rows as a formatted string.
    If the SQL is invalid, returns an error string so you can correct and retry.
    Patience cost: 1.
    """
    try:
        return _get_ctx(config).db.execute(sql)
    except Exception as exc:
        return f"SQL ERROR: {exc}\nReview the schema and fix the SQL before retrying."


@tool
def get_schema(config: RunnableConfig) -> str:
    """
    Return the full database schema in DDL format with sample data.

    Use this as the first step to understand available tables and columns.
    Patience cost: 1.
    """
    return _get_ctx(config).schema()


@tool(args_schema=SearchColumnMeaningsArgs)
def search_column_meanings(query: str, top_k: int, config: RunnableConfig) -> str:
    """
    Semantically search column meanings using a natural-language query.

    Returns the top-k most relevant column descriptions ranked by similarity.
    Prefer this over get_column_meaning() when you are not sure of the exact
    table/column name, or when you need to discover relevant columns.
    Patience cost: 0.5.
    """
    results = _get_ctx(config).vector_store().search_column_meanings(query, top_k)
    if not results:
        return "(no column meanings available)"
    lines = [doc for _meta, doc in results]
    return "\n".join(lines)


@tool(args_schema=GetColumnMeaningArgs)
def get_column_meaning(
    table_name: str, column_name: str, config: RunnableConfig
) -> str:
    """
    Return the meaning of a single column in the specified table.

    Prefer this over get_all_column_meanings() to keep context small.
    Patience cost: 0.5.
    """
    meanings = _get_ctx(config).column_meanings()
    # Key format in the JSON: "alien|TableName|ColumnName" (case-insensitive lookup)
    target = f"{table_name}|{column_name}".lower()
    for key, value in meanings.items():
        # Strip the leading "alien|" prefix if present before comparing
        normalized = "|".join(key.split("|")[1:]).lower() if "|" in key else key.lower()
        if normalized == target:
            return value
    return f"No column meaning found for '{table_name}.{column_name}'."


@tool
def get_all_external_knowledge_names(config: RunnableConfig) -> str:
    """
    Return a list of all available external knowledge identifiers.

    Use this to discover what domain knowledge is available before fetching
    full definitions.
    Patience cost: 0.5.
    """
    kb = _get_ctx(config).kb()
    names = [entry["knowledge"] for entry in kb if "knowledge" in entry]
    return (
        "\n".join(f"- {n}" for n in names) if names else "(no knowledge base available)"
    )


@tool(args_schema=GetKnowledgeDefinitionArgs)
def get_knowledge_definition(knowledge_name: str, config: RunnableConfig) -> str:
    """
    Return the definition for a named external knowledge item.

    Patience cost: 0.5.
    """
    kb = _get_ctx(config).kb()
    name_lower = knowledge_name.lower()
    for entry in kb:
        if entry.get("knowledge", "").lower() == name_lower:
            parts = []
            if entry.get("description"):
                parts.append(f"Description: {entry['description']}")
            if entry.get("definition"):
                parts.append(f"Definition: {entry['definition']}")
            if entry.get("type"):
                parts.append(f"Type: {entry['type']}")
            return "\n".join(parts) if parts else str(entry)
    return f"No knowledge definition found for '{knowledge_name}'."


@tool(args_schema=SearchKnowledgeArgs)
def search_knowledge(query: str, top_k: int, config: RunnableConfig) -> str:
    """
    Semantically search the knowledge base using a natural-language query.

    Returns the top-k most relevant knowledge entries (name, type, description,
    definition) ranked by similarity.  Prefer this over get_knowledge_definition()
    when you are not sure of the exact knowledge name, or when you need to
    discover relevant domain concepts and formulas.
    Patience cost: 0.5.
    """
    results = _get_ctx(config).vector_store().search_knowledge(query, top_k)
    if not results:
        return "(no knowledge base available)"
    sections = [
        f"### {e['knowledge']} [{e['type']}]\n"
        f"{e['description']}\n"
        f"Definition: {e['definition']}"
        for e in results
    ]
    return "\n\n".join(sections)


@tool(args_schema=LinkSchemasArgs)
def link_schemas(query: str, distance_threshold: float, config: RunnableConfig) -> str:
    """
    Select the most relevant database tables for a natural-language query.

    Uses a 7-step pipeline:
      1. All table DDLs are pre-embedded in the persistent vector store.
      2. The query is embedded with hybrid augmentation (semantic + keyword overlap).
      3. Cosine similarity is computed against ALL table embeddings.
      4. Similarities are converted to distances D = 1 - S.
      5. AgglomerativeClustering (ward linkage) auto-clusters by score gaps.
      6. Tables separate into compact clusters.
      7. The top cluster (highest mean similarity) is returned.

    Returns the DDL for each selected table formatted for direct LLM consumption.
    Call this BEFORE writing SQL to feed the LLM only the relevant schemas.
    Patience cost: 0.5.
    """
    results = _get_ctx(config).vector_store().link_schemas(query, distance_threshold)
    if not results:
        return "(no schemas found)"
    parts = [
        f"-- {r['table']}  (similarity={r['similarity']:.3f}, cluster={r['cluster']})\n"
        f"{r['ddl']}"
        for r in results
    ]
    return "\n\n".join(parts)


# ── Tool registries ───────────────────────────────────────────────────────────

# Only 'ask' suspends the graph for user input.  'submit' is a terminal
# action handled directly in the tool node (no interrupt).
HITL_TOOLS = [ask]

DB_TOOLS = [
    execute,
    get_schema,
    link_schemas,
    search_column_meanings,
    get_column_meaning,
    get_all_external_knowledge_names,
    search_knowledge,
    get_knowledge_definition,
]

ALL_TOOLS = DB_TOOLS + HITL_TOOLS + [submit]
