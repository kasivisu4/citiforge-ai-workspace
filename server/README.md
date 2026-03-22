# CitiForge AI – Backend Server

FastAPI backend for the CitiForge AI workspace.  
Provides REST endpoints for dashboard data, AI-assisted widget generation, chat streaming, session management, and the upcoming **txt2sql** feature.

---

## Quick Start

```bash
# Install Python dependencies (from repo root)
pip install fastapi uvicorn langchain-openai langchain-ollama langchain-core pydantic rich

# Start the development server  (auto-reload on file change)
uvicorn server.fastapi_server:app --reload --port 4555
```

Interactive API docs are available at:  
- Swagger UI → http://localhost:4555/docs  
- ReDoc      → http://localhost:4555/redoc  

---

## Project Structure

```
server/
  fastapi_server.py       ← App factory, middleware, router registration, lifecycle hooks
  config.py               ← Settings (LLM, CORS, txt2sql DB config)
  logger.py               ← Rich-based structured logging (get_logger / log)
  __init__.py
  data/
    sources.py            ← In-memory dashboard datasets (global-trade, manufacturing-risk, citi-financial-summary)
  models/
    hitl.py               ← Human-in-the-Loop Pydantic models
    dashboard.py          ← Dashboard request/response models + AI structured-output schema
    txt2sql.py            ← Txt2SQL models (DatabaseConfigRequest, NLQueryRequest, etc.)
  routers/
    dashboard.py          ← /dashboard/* endpoints + data helpers + 3-tier LLM logic
    sessions.py           ← /sessions CRUD
    stream.py             ← /stream SSE/NDJSON chat endpoint
    txt2sql.py            ← /txt2sql/* stubs (ready for implementation)
```

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `LMSTUDIO_BASE_URL` | `http://127.0.0.1:11434` | Base URL for LM Studio / Ollama |
| `LMSTUDIO_MODEL` | `gpt` | Model name passed to the LLM provider |
| `CORS_ORIGINS` | `*` | Comma-separated allowed origins |
| `TXT2SQL_DRIVER` | `postgresql` | Database driver (`postgresql`, `mysql`, `sqlite`, …) |
| `TXT2SQL_HOST` | `localhost` | Database host |
| `TXT2SQL_PORT` | `5432` | Database port |
| `TXT2SQL_DATABASE` | _(empty)_ | Database / schema name |
| `TXT2SQL_USER` | _(empty)_ | Database user |
| `TXT2SQL_PASSWORD` | _(empty)_ | Database password |
| `TXT2SQL_SCHEMA` | `public` | Default schema for introspection |
| `TXT2SQL_DSN` | _(empty)_ | Full DSN string; overrides individual fields |

---

## API Reference

### Dashboard  `/dashboard/*`

| Method | Path | Description |
|---|---|---|
| `GET` | `/dashboard/data-sources` | List available data sources |
| `GET` | `/dashboard/schema?source=<id>` | Return inferred column schema for a data source |
| `POST` | `/dashboard/query` | Query & aggregate dashboard rows |
| `POST` | `/dashboard/options` | Return distinct values for a filterable column |
| `POST` | `/dashboard/ai-generate` | Generate widget actions through LLM (3-tier fallback) |
| `POST` | `/dashboard/text-generate` | AI-written narrative for a Text widget |

#### `POST /dashboard/query` – example

```json
// Request
{
  "source": "global-trade",
  "widgetType": "bar",
  "prompt": "Compare trade value by industry",
  "xAxisKey": "industries"
}

// Response
{
  "source": "global-trade",
  "widgetType": "bar",
  "data": [
    { "industries": "Automotive", "value": 16100, "prev": 15100 },
    { "industries": "Electronics", "value": 20670, "prev": 19420 },
    ...
  ]
}
```

---

### Sessions  `/sessions`

| Method | Path | Description |
|---|---|---|
| `GET` | `/sessions` | List all active sessions |
| `POST` | `/sessions` | Create a new session |
| `PUT` | `/sessions/{id}` | Touch (refresh) a session |
| `DELETE` | `/sessions` | Clear all sessions |
| `POST` | `/createDataModel` | Initiate a data-model job (stub) |

---

### Stream  `/stream`

| Method | Path | Description |
|---|---|---|
| `POST` | `/stream` | Chat stream (NDJSON) – accepts JSON, multipart/form-data, or query params |

Each response chunk is a newline-delimited JSON object:

```
{"render_type":"start","total_steps":3}
{"render_type":"step","message":"Plan overview","step":1}
{"render_type":"text","message":"I will propose a table schema ...","step":1}
...
{"render_type":"done","message":"","meta":{...}}
```

---

### Txt2SQL  `/txt2sql/*`  _(placeholder – ready for implementation)_

| Method | Path | Description |
|---|---|---|
| `GET` | `/txt2sql/config` | View current (sanitised) DB config |
| `PUT` | `/txt2sql/config` | Update DB connection settings |
| `GET` | `/txt2sql/introspect` | Discover tables & columns from the live DB |
| `POST` | `/txt2sql/query` | Convert NL question → SQL, execute, return rows |
| `POST` | `/txt2sql/validate` | Dry-run / EXPLAIN a generated SQL statement |

#### `PUT /txt2sql/config` – example

```json
{
  "driver": "postgresql",
  "host": "my-db.example.com",
  "port": 5432,
  "database": "trade_db",
  "user": "readonly",
  "password": "s3cr3t",
  "schema_name": "public"
}
```

#### `POST /txt2sql/query` – example

```json
// Request
{
  "question": "Show me total imports by country for Q1",
  "schema_hint": "table: trade_transactions (country, type, value, period)",
  "max_rows": 50
}

// Response (once implemented)
{
  "sql": "SELECT country, SUM(value) FROM trade_transactions WHERE type='Imports' AND period IN ('Jan','Feb','Mar') GROUP BY country",
  "rows": [...],
  "row_count": 12,
  "columns": ["country", "sum"]
}
```

---

## Logging

All modules use the shared Rich logger:

```python
from server.logger import get_logger
log = get_logger(__name__)

log.debug("low-level detail")
log.info("Server started on port %s", 4555)
log.warning("LLM unavailable – rule-based fallback active")
log.error("Unhandled exception", exc_info=True)
```

Output is colour-coded by level and includes timestamps, file paths, and rich tracebacks.

---

## LLM Integration

Dashboard AI generation uses a **3-tier fallback** strategy:

1. **Structured output** – `llm.with_structured_output(DashboardAiResponse)` for type-safe widget actions
2. **Raw JSON parse** – plain LLM call with regex extraction if structured output fails
3. **Rule-based fallback** – keyword matching in `_rule_based_widgets()` when the LLM is unavailable

LM Studio must be running locally for tiers 1 & 2.  Tier 3 works offline.

---

## Adding a New Router

1. Create `server/routers/my_feature.py`
2. Define a `router = APIRouter()` and add your routes
3. Register it in `server/fastapi_server.py`:
   ```python
   from server.routers import my_feature
   _app.include_router(my_feature.router, prefix="/my-feature", tags=["My Feature"])
   ```
