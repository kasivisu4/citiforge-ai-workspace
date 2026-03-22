"""
Dashboard-specific Pydantic request/response models and AI schema types.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


# ── Basic data shapes ─────────────────────────────────────────────────────────


class Column(BaseModel):
    name: str
    type: str
    nullable: bool = True
    description: str | None = None


class TableResponse(BaseModel):
    tableName: str
    columns: List[Column]
    rows: List[Dict[str, Any]]
    meta: Dict[str, Any] | None = None


# ── Request models ────────────────────────────────────────────────────────────


class DashboardQueryRequest(BaseModel):
    source: str
    widgetType: str
    prompt: str = ""
    filters: Optional[Dict[str, Any]] = None
    xAxisKey: Optional[str] = None


class DashboardOptionsRequest(BaseModel):
    source: str
    column: str
    filters: Optional[Dict[str, Any]] = None


class AiGenerateRequest(BaseModel):
    message: str
    sourceId: str = "global-trade"
    existingWidgets: Optional[List[Dict[str, Any]]] = None


class TextGenerateRequest(BaseModel):
    source: str = "global-trade"
    title: str = ""
    prompt: str = ""
    filters: Optional[Dict[str, Any]] = None


# ── AI structured-output schema ───────────────────────────────────────────────


class WidgetType(str, Enum):
    bar = "bar"
    area = "area"
    line = "line"
    pie = "pie"
    heatmap = "heatmap"
    kpi = "kpi"
    grid = "grid"
    text = "text"
    report = "report"
    filter_select = "filter-select"
    filter_range = "filter-range"


class XAxisKey(str, Enum):
    name = "name"
    imports_exports = "imports_exports"
    industries = "industries"
    products = "products"
    region = "region"
    country = "country"
    period = "period"
    category = "category"
    segment = "segment"
    metric = "metric"


class WidgetAction(BaseModel):
    """A single widget to add to the dashboard (used as LLM structured output)."""

    widgetType: WidgetType = Field(description="The chart or widget type to render.")
    title: str = Field(
        description="Short, descriptive title for the widget (3-5 words)."
    )
    prompt: str = Field(
        description=(
            "What data to show. "
            "For filter-select/filter-range use the column name as the prompt."
        )
    )
    span: Literal[1, 2, 3] = Field(
        description=(
            "Width: 1=small (kpi/pie/filter), "
            "2=half-width (bar/area/line/grid default), "
            "3=full-width (heatmap/text/report)."
        )
    )
    height: Literal[1, 2, 3] = Field(
        default=1,
        description=(
            "Row-span height: 1=compact (kpi/filter/pie), "
            "2=medium (charts/grid), "
            "3=tall (report/heatmap/text with lots of data)."
        ),
    )
    xAxisKey: XAxisKey = Field(
        description=(
            "Column to group or trend by. "
            "name=monthly time-series, industries=by industry, "
            "products=by product, region=by region, "
            "country=by country, imports_exports=by trade direction."
        )
    )


class DashboardAiResponse(BaseModel):
    """Structured response returned by the dashboard AI assistant."""

    message: str = Field(
        description="Friendly 1-2 sentence explanation of what is being added."
    )
    actions: List[WidgetAction] = Field(
        description="List of widgets to add (1-6 actions)."
    )
