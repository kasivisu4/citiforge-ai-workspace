"""
server/routers/data_analysis.py – Data-analysis agent stream endpoint.

POST /data-analysis/stream  – start or resume an agent session.

Request body (JSON):
    {
        "message":     "Which observatory has the best seeing conditions?",
        "thread_id":   "session-abc",
        "hitl_resume": null
    }

When resuming after a HITL widget, send ``hitl_resume`` with the user's
answer.  Examples:
    - Binary approve:  {"approved": true}
    - Options select:  {"selected": "option_id"}
    - Form submit:     {"fields": {"name": "value"}}

Response: NDJSON stream of event objects, each terminated with ``\\n``.
    {"render_type": "message",        "node": "agent",   "type": "AIMessage", "content": "..."}
    {"render_type": "message",        "node": "tools",   "type": "ToolMessage", "content": "..."}
    {"render_type": "hitl_interrupt", "interrupts": [...]}
    {"render_type": "done",           "finished": true,  "final_sql": "SELECT ..."}
    {"render_type": "error",          "message": "..."}
"""

from __future__ import annotations

import json
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from langchain_anthropic import ChatAnthropic
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from server.config import (
    ANTHROPIC_API_KEY,
    ANTHROPIC_MODEL,
    LLM_PROVIDER,
    LMSTUDIO_BASE_URL,
    LMSTUDIO_MODEL,
    POSTGRES_DSN,
)
from server.db.postgres import PostgresClient
from server.lib.agent import create_data_analysis_agent
from server.lib.tools import DBToolContext
from server.logger import get_logger

log = get_logger(__name__)
router = APIRouter()

# ── Singleton agent (shared across requests, thread-safe) ─────────────────────

_checkpointer = MemorySaver()

if LLM_PROVIDER == "anthropic":
    _llm = ChatAnthropic(
        model=ANTHROPIC_MODEL,
        api_key=ANTHROPIC_API_KEY,
        temperature=0,
    )
else:  # openai-compatible (LM Studio, Ollama, etc.)
    _llm = ChatOpenAI(
        model=LMSTUDIO_MODEL,
        base_url=LMSTUDIO_BASE_URL,
        api_key="lm-studio",  # any non-empty string; value ignored by local servers
        temperature=0,
    )

_agent = create_data_analysis_agent(_llm, checkpointer=_checkpointer)


# ── Route ─────────────────────────────────────────────────────────────────────


@router.post("/stream", summary="Data-analysis agent stream")
async def data_analysis_stream(request: Request):
    """
    Stream data-analysis agent events as NDJSON.

    Each line is a self-contained JSON object.  Clients should buffer lines
    and parse each individually.

    HITL flow:
    1. The agent emits ``{"render_type": "hitl_interrupt", "interrupts": [...]}``
       and the stream ends.
    2. The frontend renders the appropriate widget (binary / options / form).
    3. The client sends a new POST with the same ``thread_id`` and a non-null
       ``hitl_resume`` value to continue the conversation.
    """
    payload = await request.json()
    message: str = payload.get("message", "")
    thread_id: str = payload.get("thread_id", "default")
    hitl_resume = payload.get("hitl_resume")  # None → new message, else → resume

    db = PostgresClient(dsn=POSTGRES_DSN)
    ctx = DBToolContext.from_data_dir(db=db)

    config: Dict[str, Any] = {
        "configurable": {
            "thread_id": thread_id,
            "db_context": ctx,
        }
    }

    if hitl_resume is not None:
        input_data: Any = Command(resume=hitl_resume)
        log.info("Resuming HITL  thread=%s  resume=%r", thread_id, hitl_resume)
    else:
        input_data = {
            "messages": [{"role": "user", "content": message}],
            "patience_remaining": 10.0,
            "patience_total": 10.0,
            "finished": False,
            "final_sql": None,
        }
        log.info(
            "New analysis request  thread=%s  msg=%r",
            thread_id,
            (message or "")[:60],
        )

    async def event_stream():
        try:
            async for event in _agent.astream(
                input_data, config=config, stream_mode="updates"
            ):
                for node_name, updates in event.items():
                    if node_name == "__interrupt__":
                        # Suspend point: send the interrupt payload to the client
                        interrupt_values = [
                            iv.value if hasattr(iv, "value") else iv
                            for iv in (
                                updates
                                if isinstance(updates, (list, tuple))
                                else [updates]
                            )
                        ]
                        yield json.dumps(
                            {
                                "render_type": "hitl_interrupt",
                                "interrupts": interrupt_values,
                            }
                        ) + "\n"
                    else:
                        # Normal node update – forward each message to the client
                        messages = (updates or {}).get("messages", [])
                        for msg in messages:
                            if not hasattr(msg, "content"):
                                continue
                            content = (
                                msg.content
                                if isinstance(msg.content, str)
                                else str(msg.content)
                            )
                            # Reasoning models expose thinking in additional_kwargs
                            extra = getattr(msg, "additional_kwargs", {}) or {}
                            reasoning = (
                                extra.get("reasoning")
                                or extra.get("reasoning_content")
                                or ""
                            )
                            tool_calls = getattr(msg, "tool_calls", None)

                            # Stream reasoning as a separate thinking event
                            if reasoning and not content and not tool_calls:
                                yield json.dumps(
                                    {
                                        "render_type": "thinking",
                                        "node": node_name,
                                        "content": str(reasoning),
                                    }
                                ) + "\n"
                                continue

                            if not content and not tool_calls:
                                continue

                            chunk: Dict[str, Any] = {
                                "render_type": "message",
                                "node": node_name,
                                "type": type(msg).__name__,
                                "content": content,
                            }
                            if tool_calls:
                                chunk["tool_calls"] = [
                                    {
                                        "name": tc.get("name"),
                                        "args": tc.get("args"),
                                    }
                                    for tc in tool_calls
                                ]
                            yield json.dumps(chunk) + "\n"

            # Emit final state
            graph_state = _agent.get_state(config)
            state_vals = graph_state.values if hasattr(graph_state, "values") else {}
            final_sql: str | None = state_vals.get("final_sql")

            # Auto-execute the submitted SQL and stream the results
            if final_sql:
                try:
                    results = db.execute(final_sql)
                    yield json.dumps(
                        {
                            "render_type": "results",
                            "sql": final_sql,
                            "data": results,
                        }
                    ) + "\n"
                except Exception as exec_exc:
                    yield json.dumps(
                        {
                            "render_type": "results",
                            "sql": final_sql,
                            "error": str(exec_exc),
                        }
                    ) + "\n"

            yield json.dumps(
                {
                    "render_type": "done",
                    "finished": state_vals.get("finished", False),
                    "final_sql": final_sql,
                }
            ) + "\n"

        except Exception as exc:
            log.exception("Agent stream error: %s", exc)
            yield json.dumps({"render_type": "error", "message": str(exc)}) + "\n"
        finally:
            db.close()

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")
