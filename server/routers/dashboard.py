"""
Dashboard router  –  /dashboard/*

All data-query, AI-generation, and text-generation endpoints for the
CitiForge dashboard feature, together with their supporting business logic.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from langchain_core.messages import HumanMessage, SystemMessage

from server.data.sources import CITI_METRIC_ALIASES, DASHBOARD_DATA_SOURCES
from server.logger import get_logger
from server.models.dashboard import (
    AiGenerateRequest,
    DashboardAiResponse,
    DashboardOptionsRequest,
    DashboardQueryRequest,
    TextGenerateRequest,
    WidgetType,
    XAxisKey,
)

log = get_logger(__name__)

router = APIRouter()

# ── LLM helper ────────────────────────────────────────────────────────────────
# Imported lazily so the server starts without LangChain if unused.

try:
    from langchain_openai import ChatOpenAI as _ChatOpenAI

    _OPENAI_COMPAT_AVAILABLE = True
except ImportError:
    _OPENAI_COMPAT_AVAILABLE = False

try:
    from langchain_ollama import ChatOllama as _ChatOllama

    _OLLAMA_AVAILABLE = True
except ImportError:
    _OLLAMA_AVAILABLE = False


def _get_llm():
    from server.config import LMSTUDIO_BASE_URL, LMSTUDIO_MODEL

    if _OPENAI_COMPAT_AVAILABLE:
        return _ChatOpenAI(
            model=LMSTUDIO_MODEL,
            base_url=f"{LMSTUDIO_BASE_URL}/v1",
            api_key="lm-studio",
            temperature=0,
        )
    if _OLLAMA_AVAILABLE:
        return _ChatOllama(
            model=LMSTUDIO_MODEL, base_url=LMSTUDIO_BASE_URL, temperature=0
        )
    raise RuntimeError(
        "No LangChain LLM backend available. "
        "Install langchain-openai or langchain-ollama."
    )


# ── Data helpers ──────────────────────────────────────────────────────────────


def get_dashboard_source(source_id: str) -> Dict[str, Any]:
    return (
        DASHBOARD_DATA_SOURCES.get(source_id) or DASHBOARD_DATA_SOURCES["global-trade"]
    )


def infer_dashboard_schema(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    columns: List[Dict[str, Any]] = []
    if not rows:
        return {"columns": columns}

    for name in rows[0].keys():
        sample_value = next((r[name] for r in rows if r.get(name) is not None), None)

        if isinstance(sample_value, bool):
            vtype = "boolean"
        elif isinstance(sample_value, (int, float)):
            vtype = "number"
        elif isinstance(sample_value, str):
            vtype = "string"
        else:
            vtype = "unknown"

        unique_values: list = []
        if vtype in {"string", "boolean"}:
            unique_values = sorted(
                {
                    str(r.get(name))
                    for r in rows
                    if r.get(name) is not None and str(r.get(name)).strip()
                }
            )

        numeric_values: list = []
        if vtype == "number":
            numeric_values = [
                float(r[name]) for r in rows if isinstance(r.get(name), (int, float))
            ]

        filterable = (
            bool(unique_values)
            if vtype in {"string", "boolean"}
            else bool(numeric_values)
        )
        col: Dict[str, Any] = {"name": name, "type": vtype, "filterable": filterable}

        if filterable:
            if vtype in {"string", "boolean"}:
                col["options"] = ["All", *unique_values]
            elif numeric_values:
                col["min"] = min(numeric_values)
                col["max"] = max(numeric_values)
        columns.append(col)

    return {"columns": columns}


def apply_dashboard_filters(
    rows: List[Dict[str, Any]], filters: Dict[str, Any]
) -> List[Dict[str, Any]]:
    result = rows
    for key, value in filters.items():
        if value in (None, "", "All"):
            continue

        if isinstance(value, list) and len(value) == 2:
            lo, hi = value
            result = [
                r
                for r in result
                if isinstance(r.get(key), (int, float))
                and float(lo) <= float(r[key]) <= float(hi)
            ]
            continue

        if isinstance(value, dict) and "min" in value and "max" in value:
            lo, hi = value["min"], value["max"]
            result = [
                r
                for r in result
                if isinstance(r.get(key), (int, float))
                and float(lo) <= float(r[key]) <= float(hi)
            ]
            continue

        result = [r for r in result if str(r.get(key)) == str(value)]

    return result


def get_dashboard_column_options(rows: List[Dict[str, Any]], column: str) -> List[str]:
    values = sorted(
        {
            str(r.get(column))
            for r in rows
            if r.get(column) is not None and str(r.get(column)).strip()
        }
    )
    return ["All", *values]


# ── Metric narrowing (Citi multi-metric datasets) ─────────────────────────────


def _narrow_by_metric(rows: List[Dict[str, Any]], prompt: str) -> List[Dict[str, Any]]:
    """Narrow multi-metric rows to only those matching the widget prompt.

    Resolution order:
    1. Alias lookup   – handles abbreviations (TBVPS, CET1, ROTA …).
    2. Exact name     – prompt IS the metric name.
    3. Word-overlap   – scores metric names against prompt keywords.
    """
    if not rows:
        return rows
    names = list({str(r.get("name", "")) for r in rows})
    if len(names) <= 1:
        return rows

    p = prompt.lower().strip()

    # 1. Alias lookup (longest match wins)
    best_len, best_canonical = 0, None
    for alias, canonical in CITI_METRIC_ALIASES.items():
        if alias in p and len(alias) > best_len and canonical in names:
            best_len, best_canonical = len(alias), canonical
    if best_canonical:
        filtered = [r for r in rows if str(r.get("name", "")) == best_canonical]
        if filtered:
            return filtered

    # 2. Exact name
    for name in names:
        if name.lower() == p:
            return [r for r in rows if str(r.get("name", "")) == name]

    # 3. Word-overlap scoring
    _stop = {
        "the",
        "and",
        "for",
        "per",
        "of",
        "in",
        "at",
        "to",
        "by",
        "as",
        "a",
        "an",
        "all",
        "with",
        "over",
        "show",
        "add",
        "get",
        "value",
        "values",
        "latest",
        "trend",
        "growth",
        "chart",
        "2020",
        "2024",
    }

    def _sig(s: str) -> set:
        return {
            w
            for w in re.sub(r"[(%$,.]", "", s).lower().split()
            if len(w) > 2 and w not in _stop
        }

    prompt_words = _sig(p)
    scored = [(name, len(_sig(name) & prompt_words)) for name in names]
    best = max(s for _, s in scored)
    if best == 0:
        return rows

    matched = {name for name, s in scored if s == best}
    filtered = [r for r in rows if str(r.get("name", "")) in matched]
    return filtered if filtered else rows


# ── Response builder ──────────────────────────────────────────────────────────

# Keys that are time-series axes (should NOT trigger categorical aggregation)
_TIME_KEYS = {"name", "date", "month", "year", "quarter", "week", "period", "time"}


def _aggregate_by_key(
    rows: List[Dict[str, Any]], group_key: str
) -> List[Dict[str, Any]]:
    seen: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        gval = str(row.get(group_key) or "Unknown")
        if gval not in seen:
            seen[gval] = {group_key: gval, "value": 0, "prev": 0}
        seen[gval]["value"] += int(row.get("value", 0))
        seen[gval]["prev"] += int(row.get("prev", 0))
    return list(seen.values())


def build_dashboard_response(
    widget_type: str,
    rows: List[Dict[str, Any]],
    prompt: str,
    x_axis_key: Optional[str] = None,
) -> Any:
    prompt_lower = (prompt or "").lower()

    if widget_type == "filter-range":
        if not rows:
            return [0, 100]
        values = [int(r.get("value", 0)) for r in rows]
        return [min(values), max(values)]

    if widget_type == "text":
        return []

    if widget_type not in ("report", "grid"):
        rows = _narrow_by_metric(rows, prompt)

    if widget_type in ("report", "grid"):
        return [dict(r) for r in rows]

    if widget_type == "pie":
        group_column = x_axis_key or "industries"
        if not x_axis_key and rows:
            str_cols = [
                k for k, v in rows[0].items() if isinstance(v, str) and k != "name"
            ]
            if str_cols:
                group_column = str_cols[0]
        grouped: Dict[str, int] = {}
        for r in rows:
            gval = str(r.get(group_column) or "Unknown")
            grouped[gval] = grouped.get(gval, 0) + int(r.get("value", 0))
        return [
            {"name": k, "value": v, "_filterKey": group_column, "_filterValue": k}
            for k, v in grouped.items()
        ]

    if widget_type == "kpi":
        periods = sorted(
            {str(r.get("period", "")) for r in rows if r.get("period")}, reverse=True
        )
        if len(periods) > 1:
            latest_rows = [r for r in rows if str(r.get("period", "")) == periods[0]]
            if latest_rows:
                rows = latest_rows

        units = {str(r.get("unit", "")) for r in rows if r.get("unit")}
        unit = next(iter(units), "") if len(units) == 1 else ""

        def _change(cur: float, prv: float) -> str:
            sign = "+" if cur >= prv else ""
            pct = ((cur - prv) / abs(prv) * 100) if prv else 0.0
            return f"{sign}{pct:.1f}%"

        if unit == "%":
            vals = [float(r.get("value", 0)) for r in rows]
            prevs = [float(r.get("prev", 0)) for r in rows]
            cur = sum(vals) / len(vals) if vals else 0.0
            prv = sum(prevs) / len(prevs) if prevs else 0.0
            return [
                {
                    "value": f"{cur:.2f}%",
                    "change": _change(cur, prv),
                    "positive": cur >= prv,
                }
            ]

        if unit == "$":
            vals = [float(r.get("value", 0)) for r in rows]
            prevs = [float(r.get("prev", 0)) for r in rows]
            cur = sum(vals) / len(vals) if vals else 0.0
            prv = sum(prevs) / len(prevs) if prevs else 0.0
            return [
                {
                    "value": f"${cur:.2f}",
                    "change": _change(cur, prv),
                    "positive": cur >= prv,
                }
            ]

        total_current = sum(int(r.get("value", 0)) for r in rows)
        total_prev = sum(int(r.get("prev", 0)) for r in rows)
        change_pct = (
            ((total_current - total_prev) / total_prev * 100) if total_prev else 0.0
        )
        sign = "+" if change_pct >= 0 else ""

        if "risk" in prompt_lower:
            normalized = min(100, max(0, int(total_current / 120)))
            return [
                {
                    "value": f"{normalized}/100",
                    "change": f"{sign}{change_pct:.1f}%",
                    "positive": change_pct >= 0,
                }
            ]

        return [
            {
                "value": f"${total_current:,.0f}M",
                "change": f"{sign}{change_pct:.1f}%",
                "positive": change_pct >= 0,
            }
        ]

    # bar / area / line
    if (
        widget_type in ("bar", "area", "line")
        and x_axis_key
        and x_axis_key not in _TIME_KEYS
    ):
        return _aggregate_by_key(rows, x_axis_key)

    if widget_type in ("bar", "area", "line") and rows:
        xk = x_axis_key or "name"
        x_vals = [r.get(xk) for r in rows]
        if len(x_vals) != len(set(x_vals)):
            return _aggregate_by_key(rows, xk)

    if (
        x_axis_key
        and x_axis_key not in {"name"}
        and widget_type in ("bar", "area", "line")
    ):
        rows = sorted(rows, key=lambda r: str(r.get(x_axis_key, "")))

    return [dict(r) for r in rows]


# ── AI system prompt ──────────────────────────────────────────────────────────

_AI_SYSTEM_PROMPT = """You are a dashboard widget generator for CitiForge (financial trade analytics).

OUTPUT RULE: Respond with ONLY a single valid JSON object. No markdown fences, no prose before or after, no reasoning text, no comments.

JSON SCHEMA (follow exactly):
{{
  "message": "<1-2 sentence summary of what is being added>",
  "actions": [
    {{
      "widgetType": "<bar|area|line|pie|heatmap|kpi|grid|text|report|filter-select|filter-range>",
      "title": "<3-5 word title>",
      "prompt": "<what data to show; for filter-select/filter-range use the column name>",
      "span": <1|2|3>,
      "height": <1|2|3>,
      "xAxisKey": "<name|imports_exports|industries|products|region|country|period|category|segment|metric>"
    }}
  ]
}}

SPAN RULES (mandatory):
  kpi=1  pie=1  filter-select=1  filter-range=1
  bar=2  area=2  line=2  grid=2
  heatmap=3  text=3  report=3

HEIGHT RULES:
  kpi=1  pie=1  filter-select=1  filter-range=1
  bar=2  area=2  line=2  grid=2
  heatmap=3  text=3  report=3

XAXISKEY RULES:
  monthly / time-series trend  →  name
  group by industry             →  industries
  group by product              →  products
  group by region               →  region
  group by country              →  country
  imports vs exports            →  imports_exports
  Citi financial by year        →  period
  Citi financial by category    →  category
  Citi financial by metric name →  metric
  Citi financial by segment     →  segment

DATA SOURCE: {source_id}
COLUMNS: name, imports_exports, industries ({industries}), products ({products}),
  region, country, value, prev
  [citi-financial-summary also has: period, category, segment, metric, unit]

EXISTING WIDGETS: {existing_widgets}

USER REQUEST: {user_message}

JSON output:
"""

_TEXT_SYSTEM_PROMPT = """You are a financial analyst writing a concise dashboard report section for CitiForge.

Data source: {source_id}
Section title: {title}
User instruction: {prompt}

Summary statistics from the current dataset (after filters applied):
  Total rows: {total_rows}
  Value range: {min_val:,} – {max_val:,}
  Industries in view: {industries}
  Regions in view: {regions}

Write 2–4 sentences of plain-language analysis suitable for an executive dashboard.
Be specific about the numbers where possible. Do not use markdown headings or bullet points.
"""


# ── Rule-based widget fallback ─────────────────────────────────────────────────


def _w(wt: str, title: str, prompt: str, span: int, x: str, height: int = 1) -> dict:
    return {
        "type": "add_widget",
        "widgetType": wt,
        "title": title,
        "prompt": prompt,
        "span": span,
        "height": height,
        "xAxisKey": x,
    }


def _rule_based_widgets(message: str, source_id: str = "global-trade") -> list:
    """Keyword-driven widget builder used when the LLM returns no actions."""
    m = message.lower()
    widgets: list = []

    # ── Citi-specific ─────────────────────────────────────────────────────────
    if any(k in m for k in ("citi executive", "citi full", "full citi")):
        return [
            _w("filter-select", "Filter: Period", "period", 1, "period"),
            _w("filter-select", "Filter: Category", "category", 1, "category"),
            _w("kpi", "Total Assets", "Total Assets", 1, "name"),
            _w("kpi", "CET1 Capital Ratio", "CET1 Capital (%)", 1, "name"),
            _w("kpi", "Common Equity", "Common Equity", 1, "name"),
            _w(
                "heatmap",
                "Financial Metrics Heatmap",
                "Heatmap of all Citi financial metrics",
                3,
                "name",
                3,
            ),
            _w(
                "report",
                "Full Citi Report",
                "Complete Citi financial data with all metrics",
                3,
                "name",
                3,
            ),
        ]

    if any(
        k in m
        for k in ("cet1", "tier 1", "tier1", "basel", "capital ratio", "total capital")
    ):
        return [
            _w("kpi", "CET1 Capital Ratio", "CET1 Capital (%)", 1, "name"),
            _w("kpi", "Tier 1 Capital", "Tier 1 Capital (%)", 1, "name"),
            _w("kpi", "Supp. Leverage Ratio", "Supp. Leverage (%)", 1, "name"),
            _w(
                "bar",
                "Basel III Capital Ratios",
                "Compare Basel III capital ratios by metric",
                3,
                "name",
                2,
            ),
        ]

    if any(k in m for k in ("rota", "roce", "rotce", "profitability", "return on")):
        return [
            _w("kpi", "ROTA (%)", "ROTA (%)", 1, "name"),
            _w("kpi", "ROCE Common (%)", "ROCE Common (%)", 1, "name"),
            _w("kpi", "RoTCE (%)", "RoTCE (%)", 1, "name"),
            _w(
                "bar",
                "Profitability Metrics",
                "Compare ROTA ROCE RoTCE Efficiency Ratio by metric",
                3,
                "name",
                2,
            ),
        ]

    if any(
        k in m
        for k in ("tbvps", "tangible book", "dividend payout", "book value per share")
    ):
        return [
            _w("kpi", "Dividend Payout", "Dividend Payout (%)", 1, "name"),
            _w("kpi", "TBVPS", "TBVPS ($)", 1, "name"),
            _w("area", "TBVPS 5-Year Growth", "TBVPS ($)", 2, "period", 2),
            _w(
                "line", "Efficiency Ratio Trend", "Efficiency Ratio (%)", 2, "period", 2
            ),
        ]

    if any(
        k in m
        for k in ("balance sheet", "total assets", "total deposits", "long-term debt")
    ):
        return [
            _w("filter-select", "Filter: Period", "period", 1, "period"),
            _w("kpi", "Total Assets", "Total Assets", 1, "name"),
            _w("kpi", "Total Deposits", "Total Deposits", 1, "name"),
            _w("kpi", "Common Equity", "Common Equity", 1, "name"),
            _w(
                "bar",
                "Balance Sheet by Year",
                "Total Assets and Deposits by period 2020-2024",
                3,
                "period",
                2,
            ),
            _w(
                "report",
                "Balance Sheet Report",
                "Show all Balance Sheet metrics with year-over-year values",
                3,
                "name",
                3,
            ),
        ]

    if any(k in m for k in ("efficiency ratio", "efficiency")):
        return [
            _w("filter-select", "Filter: Category", "category", 1, "category"),
            _w("kpi", "Efficiency Ratio", "Efficiency Ratio (%)", 1, "name"),
            _w(
                "line", "Efficiency Ratio Trend", "Efficiency Ratio (%)", 2, "period", 2
            ),
            _w(
                "text",
                "Performance Summary",
                "Executive summary of Citi performance and efficiency 2020-2024",
                3,
                "name",
                2,
            ),
        ]

    # ── Generic trade ─────────────────────────────────────────────────────────
    if any(k in m for k in ("full", "overview", "complete")):
        return [
            _w("kpi", "Total Trade Value", "Headline total trade value", 1, "name"),
            _w("kpi", "YoY Change", "Period-over-period trade change", 1, "name"),
            _w(
                "bar",
                "Trade by Industry",
                "Compare trade value by industry",
                2,
                "industries",
                2,
            ),
            _w(
                "filter-select", "Filter: Type", "imports_exports", 1, "imports_exports"
            ),
            _w("filter-select", "Filter: Industry", "industries", 1, "industries"),
        ]

    if "manufacturing" in m and "risk" in m:
        return [
            _w("kpi", "Risk Score", "Manufacturing risk score", 1, "name"),
            _w("kpi", "Total Value", "Headline trade value", 1, "name"),
            _w(
                "heatmap",
                "Risk Heatmap",
                "Color intensity across months and metrics",
                3,
                "name",
                3,
            ),
            _w("bar", "Value by Country", "Compare value by country", 2, "country", 2),
            _w("filter-select", "Filter: Industry", "industries", 1, "industries"),
        ]

    x_key = (
        "country"
        if "country" in m
        else (
            "region"
            if "region" in m
            else (
                "imports_exports"
                if any(k in m for k in ("import", "export"))
                else (
                    "industries"
                    if "industr" in m
                    else "products" if "product" in m else "name"
                )
            )
        )
    )

    if "kpi" in m or "metric" in m or "card" in m:
        count = 3 if ("top 3" in m or "three" in m) else 1
        for i in range(count):
            widgets.append(
                _w(
                    "kpi",
                    f"KPI {i+1}" if count > 1 else "Key Metric",
                    "Headline trade value",
                    1,
                    "name",
                )
            )
    if any(k in m for k in ("bar chart", "bar", "column")):
        widgets.append(
            _w(
                "bar",
                "Bar Chart",
                f"Compare trade value by {x_key.replace('_',' ')}",
                2,
                x_key,
                2,
            )
        )
    if any(k in m for k in ("area", "trend")):
        widgets.append(
            _w("area", "Trend Chart", "Monthly trend over time", 2, "name", 2)
        )
    if any(k in m for k in ("line chart", "line", "previous vs", "prev vs")):
        widgets.append(
            _w("line", "Line Chart", "Multi-series trend comparison", 2, "name", 2)
        )
    if "pie" in m:
        pie_x = (
            "industries"
            if "industr" in m
            else "products" if "product" in m else "imports_exports"
        )
        widgets.append(_w("pie", "Distribution", f"Distribution by {pie_x}", 1, pie_x))
    if "heatmap" in m:
        widgets.append(
            _w(
                "heatmap",
                "Heatmap",
                "Color intensity across months and metrics",
                3,
                "name",
                3,
            )
        )
    if "grid" in m or "table" in m or "rows" in m:
        widgets.append(
            _w("grid", "Data Grid", "All trade rows in tabular view", 2, "name", 2)
        )
    if any(k in m for k in ("report table", "report", "detailed")):
        widgets.append(
            _w(
                "report",
                "Data Report",
                "Show all data in a detailed report table",
                3,
                "name",
                3,
            )
        )
    if any(k in m for k in ("text", "summary", "executive")):
        widgets.append(
            _w(
                "text",
                "Report Summary",
                "Executive summary of current trade data",
                3,
                "name",
                2,
            )
        )
    if "filter" in m and "range" not in m:
        widgets.append(
            _w("filter-select", "Filter: Industry", "industries", 1, "industries")
        )
    if "range filter" in m or "range" in m:
        widgets.append(_w("filter-range", "Trade Value Range", "value", 1, "name"))

    if not widgets:
        if source_id == "citi-financial-summary":
            widgets = [
                _w("filter-select", "Filter: Period", "period", 1, "period"),
                _w("kpi", "Total Assets", "Total Assets", 1, "name"),
                _w("kpi", "CET1 Capital Ratio", "CET1 Capital (%)", 1, "name"),
                _w(
                    "bar",
                    "Balance Sheet by Year",
                    "Total Assets and Deposits by period",
                    3,
                    "period",
                    2,
                ),
            ]
        else:
            widgets = [
                _w("kpi", "Total Trade Value", "Headline total trade value", 1, "name"),
                _w(
                    "bar",
                    "Trade by Industry",
                    "Compare trade value by industry",
                    2,
                    "industries",
                    2,
                ),
                _w(
                    "filter-select",
                    "Filter: Type",
                    "imports_exports",
                    1,
                    "imports_exports",
                ),
            ]
    return widgets


def _extract_json(text: str) -> dict | None:
    text = re.sub(r"```[a-zA-Z]*\n?", "", text).strip()
    m = re.search(r"(\{.*\})", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


# ── Route handlers ────────────────────────────────────────────────────────────


@router.get("/data-sources", summary="List available dashboard data sources")
async def list_dashboard_data_sources():
    log.info("GET /dashboard/data-sources")
    return {
        "sources": [
            {"id": sid, "label": src["label"]}
            for sid, src in DASHBOARD_DATA_SOURCES.items()
        ]
    }


@router.get("/schema", summary="Return inferred column schema for a data source")
async def get_dashboard_schema(source: Optional[str] = None):
    selected = source or "global-trade"
    log.info("GET /dashboard/schema  source=%s", selected)
    src = get_dashboard_source(selected)
    return {"source": selected, "schema": infer_dashboard_schema(src["rows"])}


@router.post("/query", summary="Query and aggregate dashboard data")
async def query_dashboard_data(payload: DashboardQueryRequest):
    log.info(
        "POST /dashboard/query  source=%s widget=%s",
        payload.source,
        payload.widgetType,
    )
    src = get_dashboard_source(payload.source)
    rows = apply_dashboard_filters(src["rows"], payload.filters or {})
    result = build_dashboard_response(
        payload.widgetType, rows, payload.prompt, payload.xAxisKey
    )
    return {"source": payload.source, "widgetType": payload.widgetType, "data": result}


@router.post("/options", summary="Return distinct values for a filterable column")
async def get_dashboard_options(payload: DashboardOptionsRequest):
    log.info(
        "POST /dashboard/options  source=%s column=%s",
        payload.source,
        payload.column,
    )
    src = get_dashboard_source(payload.source)
    scoped_filters = {
        k: v for k, v in (payload.filters or {}).items() if k != payload.column
    }
    rows = apply_dashboard_filters(src["rows"], scoped_filters)
    options = get_dashboard_column_options(rows, payload.column)
    return {"source": payload.source, "column": payload.column, "options": options}


@router.post("/ai-generate", summary="Generate dashboard widget actions via LLM")
async def ai_generate_dashboard(payload: AiGenerateRequest):
    log.info(
        "POST /dashboard/ai-generate  source=%s  message=%r",
        payload.sourceId,
        payload.message[:80],
    )
    src = get_dashboard_source(payload.sourceId)
    schema = src.get("schema", {})
    existing_summary = (
        ", ".join(
            f"{w.get('type','?')} '{w.get('title','?')}'"
            for w in payload.existingWidgets
        )
        if payload.existingWidgets
        else "none"
    )

    prompt_text = _AI_SYSTEM_PROMPT.format(
        source_id=payload.sourceId,
        industries=", ".join(v for v in schema.get("industries", []) if v != "All"),
        products=", ".join(v for v in schema.get("products", []) if v != "All"),
        existing_widgets=existing_summary,
        user_message=payload.message,
    )

    actions: list = []
    response_message = ""
    used_fallback = False

    # Tier 1: structured output
    try:
        structured_llm = _get_llm().with_structured_output(DashboardAiResponse)
        result: DashboardAiResponse = await structured_llm.ainvoke(
            [HumanMessage(content=prompt_text)]
        )
        if result.actions:
            actions = [
                {
                    "type": "add_widget",
                    "widgetType": a.widgetType.value,
                    "title": a.title,
                    "prompt": a.prompt,
                    "span": a.span,
                    "height": a.height,
                    "xAxisKey": a.xAxisKey.value,
                }
                for a in result.actions
            ]
            response_message = result.message
            log.info("LLM structured output returned %d action(s)", len(actions))
    except Exception as exc:
        log.warning("LLM structured output failed: %s", exc)

    # Tier 2: raw JSON parse
    if not actions:
        try:
            llm = _get_llm()
            raw = await llm.ainvoke([HumanMessage(content=prompt_text)])
            raw_text = raw.content if hasattr(raw, "content") else str(raw)
            parsed = _extract_json(raw_text)
            if parsed and isinstance(parsed.get("actions"), list) and parsed["actions"]:
                valid_types = {t.value for t in WidgetType}
                valid_keys = {k.value for k in XAxisKey}
                for a in parsed["actions"]:
                    wt = a.get("widgetType")
                    xk = a.get("xAxisKey")
                    if wt in valid_types and (xk in valid_keys or xk is None):
                        actions.append(
                            {
                                "type": "add_widget",
                                "widgetType": a["widgetType"],
                                "title": str(a.get("title", a["widgetType"])),
                                "prompt": str(a.get("prompt", "")),
                                "span": int(a.get("span", 2)),
                                "height": int(a.get("height", 1)),
                                "xAxisKey": a["xAxisKey"],
                            }
                        )
                response_message = str(parsed.get("message", ""))
                log.info("LLM raw JSON returned %d action(s)", len(actions))
        except Exception as exc:
            log.warning("LLM raw JSON parse failed: %s", exc)

    # Tier 3: rule-based fallback
    if not actions:
        actions = _rule_based_widgets(payload.message, payload.sourceId)
        response_message = f'Built your dashboard from: "{payload.message}"'
        used_fallback = True
        log.info("Using rule-based fallback (%d actions)", len(actions))

    return {
        "ok": True,
        "message": response_message or f"Added {len(actions)} widget(s).",
        "actions": actions,
        "fallback": used_fallback,
    }


@router.post(
    "/text-generate", summary="Generate AI-written text for a dashboard Text widget"
)
async def generate_text_content(payload: TextGenerateRequest):
    log.info(
        "POST /dashboard/text-generate  source=%s  title=%r",
        payload.source,
        payload.title,
    )
    src = get_dashboard_source(payload.source)
    rows = apply_dashboard_filters(src["rows"], payload.filters or {})

    values = [
        int(r.get("value", 0)) for r in rows if isinstance(r.get("value"), (int, float))
    ]
    min_val = min(values) if values else 0
    max_val = max(values) if values else 0
    industries = sorted(
        {str(r.get("industries", "")) for r in rows if r.get("industries")}
    )
    regions = sorted({str(r.get("region", "")) for r in rows if r.get("region")})

    system_content = _TEXT_SYSTEM_PROMPT.format(
        source_id=payload.source,
        title=payload.title or "Report Section",
        prompt=payload.prompt or "Summarise the current data view.",
        total_rows=len(rows),
        min_val=min_val,
        max_val=max_val,
        industries=", ".join(industries) if industries else "all",
        regions=", ".join(regions) if regions else "all",
    )

    try:
        llm = _get_llm()
        # Use HumanMessage so models that require a user turn in their jinja
        # prompt template (e.g. many LM Studio models) don't reject the call.
        result = await llm.ainvoke([HumanMessage(content=system_content)])
        text_content = result.content if hasattr(result, "content") else str(result)
        return {"ok": True, "text": text_content.strip()}
    except Exception as exc:
        log.warning("LLM text generate failed: %s – using fallback", exc)
        fallback = (
            f"This section covers {len(rows)} data point(s) for "
            f"{payload.source.replace('-', ' ').title()}. "
            f"Trade values range from {min_val:,} to {max_val:,}. "
            f"Industries represented: {', '.join(industries) if industries else 'N/A'}. "
            f"Regions in view: {', '.join(regions) if regions else 'N/A'}."
        )
        return {"ok": True, "text": fallback, "fallback": True, "error": str(exc)}
