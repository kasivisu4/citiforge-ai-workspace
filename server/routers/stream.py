"""
Stream router  –  POST /stream

Handles chat streaming, HITL action results, and the streaming
LLM pipeline that drives the data-model creation flow.
"""

from __future__ import annotations

import asyncio
import json
from typing import List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from server.logger import get_logger
from server.models.hitl import HITLAction, HITLActionResult, HITLOption

log = get_logger(__name__)
router = APIRouter()


# ── Suggested-query builder ───────────────────────────────────────────────────


def _build_suggested_queries(input_text: str = "") -> List[dict]:
    text = (input_text or "").lower()
    if "migration" in text or "sql" in text:
        return [
            {
                "id": "sq_generate_sql",
                "title": "⚡ Generate Migration",
                "description": "Create SQL migration from the latest schema.",
                "prompt": "Generate SQL migration script for this schema.",
                "variant": "primary",
            },
            {
                "id": "sq_edit_schema",
                "title": "🛠 Edit Schema",
                "description": "Adjust fields and naming before apply.",
                "prompt": "Edit the schema with my latest changes.",
            },
            {
                "id": "sq_validate_model",
                "title": "🧪 Validate Model",
                "description": "Run consistency and type checks.",
                "prompt": "Validate this model and list any risks or inconsistencies.",
            },
        ]
    return [
        {
            "id": "sq_generate_sql",
            "title": "⚡ Generate Migration",
            "description": "Create migration SQL from your latest schema.",
            "prompt": "Generate SQL migration script for this schema.",
            "variant": "primary",
        },
        {
            "id": "sq_edit_schema",
            "title": "🛠 Edit Schema",
            "description": "Adjust fields, enums, and naming quickly.",
            "prompt": "Edit the schema with my latest changes.",
        },
        {
            "id": "sq_seed_data",
            "title": "🌱 Create Seed Data",
            "description": "Generate realistic sample records for testing.",
            "prompt": "Create representative seed data for this schema.",
        },
    ]


def _post_hitl_suggested_queries(action_id: str) -> List[dict]:
    """Return context-appropriate suggested queries after a HITL action."""
    base = [
        {
            "id": "sq_generate_sql",
            "title": "⚡ Generate Migration",
            "description": "Create migration SQL from the latest schema.",
            "prompt": "Generate SQL migration script for this schema.",
            "variant": "primary",
        },
        {
            "id": "sq_edit_schema",
            "title": "🛠 Edit Schema",
            "description": "Adjust fields, enums, and naming before finalizing.",
            "prompt": "Edit the schema with my latest changes.",
        },
        {
            "id": "sq_refine_constraints",
            "title": "✅ Tighten Rules",
            "description": "Add nullable, compliance, and naming constraints.",
            "prompt": "Refine this schema with stricter constraints.",
        },
        {
            "id": "sq_add_indexes",
            "title": "📈 Suggest Indexes",
            "description": "Recommend indexes for read/write performance.",
            "prompt": "Suggest indexes and explain expected performance impact.",
        },
    ]

    if action_id == "submit_form":
        return [
            {
                "id": "sq_generate_sql",
                "title": "⚡ Generate Migration",
                "description": "Create SQL for the approved schema values.",
                "prompt": "Generate SQL migration using the approved form values.",
                "variant": "primary",
            },
            {
                "id": "sq_edit_schema",
                "title": "🛠 Edit Schema",
                "description": "Update the model.",
                "prompt": "Edit the approved schema.",
            },
            {
                "id": "sq_validate_model",
                "title": "🧪 Validate Model",
                "description": "Run consistency checks.",
                "prompt": "Validate this model.",
            },
            {
                "id": "sq_seed_data",
                "title": "🌱 Create Seed Data",
                "description": "Generate sample records.",
                "prompt": "Create seed data for this schema.",
            },
        ]

    if action_id in {"modify", "edit_schema"}:
        return [
            {
                "id": "sq_generate_sql",
                "title": "⚡ Generate Migration",
                "description": "Build SQL once edits are complete.",
                "prompt": "Generate SQL migration for the updated schema.",
                "variant": "primary",
            },
            {
                "id": "sq_edit_schema",
                "title": "🛠 Edit Schema",
                "description": "Continue refining.",
                "prompt": "Edit core fields and enums.",
            },
            {
                "id": "sq_compare_versions",
                "title": "🔎 Compare Versions",
                "description": "Highlight changes from prior proposal.",
                "prompt": "Compare current and previous schema versions.",
            },
            {
                "id": "sq_collect_requirements",
                "title": "🧩 Capture Gaps",
                "description": "List open questions before approval.",
                "prompt": "List missing requirements to confirm before approval.",
            },
        ]

    return base


# ── Route handler ─────────────────────────────────────────────────────────────


@router.post("/stream", summary="Chat stream endpoint (SSE / NDJSON)")
async def stream(request: Request):
    """
    Accept chat messages and stream NDJSON chunks back to the client.

    Handles three content-types:
    - ``application/json``     – standard JSON body
    - ``multipart/form-data``  – file-attachment uploads
    - query-string fallback
    """
    content_type = request.headers.get("content-type", "")
    input_text = ""
    message_id = ""
    hitl_action_result: HITLActionResult | None = None

    # ── Parse request ─────────────────────────────────────────────────────────
    if "application/json" in content_type:
        payload = await request.json()
        input_text = payload.get("message", payload.get("input", ""))
        message_id = payload.get("id", "")
        raw_hitl = payload.get("hitlActionResult")
        if raw_hitl:
            hitl_action_result = (
                HITLActionResult.model_validate(raw_hitl)
                if hasattr(HITLActionResult, "model_validate")
                else HITLActionResult.parse_obj(raw_hitl)
            )
    elif "multipart/form-data" in content_type:
        form = await request.form()
        input_text = form.get("message", "") or form.get("input", "") or ""
        message_id = form.get("id", "") or ""
        _ = form.getlist("files") if hasattr(form, "getlist") else []
    else:
        input_text = request.query_params.get(
            "message", request.query_params.get("input", "")
        )
        message_id = request.query_params.get("id", "")

    log.info(
        "POST /stream  msg=%r  id=%s",
        (input_text or "")[:60],
        message_id[:8] if message_id else "-",
    )

    # ── HITL action result path ───────────────────────────────────────────────
    if hitl_action_result is not None:
        result_payload = (
            hitl_action_result.model_dump()
            if hasattr(hitl_action_result, "model_dump")
            else hitl_action_result.dict()
        )
        action_id = str(result_payload.get("actionId") or "")
        log.info("HITL result received  actionId=%s", action_id)
        suggested_queries = _post_hitl_suggested_queries(action_id)

        async def _hitl_stream():
            yield json.dumps(
                {
                    "render_type": "done",
                    "message": "HITL action result received.",
                    "meta": {
                        "hitlActionResult": result_payload,
                        "suggestedQueries": suggested_queries,
                    },
                }
            ) + "\n"

        return StreamingResponse(_hitl_stream(), media_type="application/x-ndjson")

    # ── Normal streaming pipeline ─────────────────────────────────────────────
    async def _await_disconnect(req: Request) -> bool:
        try:
            return await req.is_disconnected()
        except Exception:
            return True

    async def event_stream():
        yield json.dumps({"render_type": "start", "total_steps": 3}) + "\n"

        # Step 1 – Plan overview
        yield json.dumps(
            {"render_type": "step", "message": "Plan overview", "step": 1}
        ) + "\n"
        for chunk in [
            "I will propose a table schema for your products. ",
            "First I will list columns and types. ",
            "Then I will return the full table payload for rendering.",
        ]:
            if await _await_disconnect(request):
                return
            yield json.dumps(
                {
                    "render_type": "text",
                    "message": chunk,
                    "step": 1,
                    "step_name": "Plan overview",
                }
            ) + "\n"
            await asyncio.sleep(2)

        # Step 2 – Prepare payload
        yield json.dumps(
            {"render_type": "step", "message": "Prepare table payload", "step": 2}
        ) + "\n"
        table_rows = [
            {
                "id": "p1",
                "name": "Product A",
                "price": 9.99,
                "currency": "USD",
                "available_since": "2024-01-10T00:00:00Z",
            },
            {
                "id": "p2",
                "name": "Product B",
                "price": 19.99,
                "currency": "USD",
                "available_since": "2024-02-15T00:00:00Z",
            },
        ]

        # Step 3 – Finalise with HITL
        yield json.dumps(
            {"render_type": "step", "message": "Finalize", "step": 3}
        ) + "\n"

        hitl = HITLAction(
            type="binary",
            title="Review and approve data model plan",
            message="Provide the final details, then submit the approval.",
            options=[
                HITLOption(
                    id="approve_plan",
                    label="Approve",
                    description="Approve and continue.",
                    style={"variant": "primary"},
                ),
                HITLOption(
                    id="edit_schema",
                    label="Edit Schema",
                    description="Make changes before approval.",
                    style={"variant": "secondary"},
                ),
            ],
            style={"variant": "card"},
            metadata={
                "hint": "Choose Approve to continue, or Edit Schema to revise first."
            },
        )

        hitl_payload = hitl.model_dump() if hasattr(hitl, "model_dump") else hitl.dict()
        yield json.dumps(
            {
                "type": "done",
                "content": "",
                "meta": {
                    "hitl": hitl_payload,
                    "tableDataString": json.dumps(table_rows),
                    "suggestedQueries": _build_suggested_queries(input_text),
                },
                "render_type": "done",
                "message": "",
            }
        ) + "\n"

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")
