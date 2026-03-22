"""
Integration test: SNQI variation across weather conditions via data-analysis API.

Sends the natural-language question to POST /data-analysis/stream, consumes
the NDJSON event stream, auto-approves any HITL SQL-submission interrupt, then
validates the final results event.

Stream event types (from data_analysis.py router):
    render_type="message"       – agent reasoning / tool call output
    render_type="thinking"      – LLM reasoning trace
    render_type="hitl_interrupt"– agent paused, awaiting user input
    render_type="results"       – SQL executed, plain-text table in "data"
    render_type="done"          – session finished; carries "final_sql"
    render_type="error"         – unrecoverable agent error

HITL resume payload for SQL approval: {"approved": true}
"""

import json
import uuid

import pytest
import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_URL = "http://localhost:4555"
STREAM_ENDPOINT = f"{BASE_URL}/data-analysis/stream"
REQUEST_TIMEOUT = 180  # seconds – allow time for the LLM to reason

QUESTION = (
    "I want to analyze how the Signal-to-Noise Quality Indicator (SNQI) varies "
    "across different weather conditions. For each weather condition, give the "
    "weather condition name, the average SNQI, the median SNQI, and count how many "
    "analyzable signals there are. Sort the result by average SNQI in descending order."
)

EXPECTED_COLUMNS = {
    "weather_condition",
    "avg_snqi",
    "median_snqi",
    "analyzable_signal_count",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iter_stream(message: str, thread_id: str, hitl_resume=None):
    """POST to the stream endpoint and yield parsed NDJSON event dicts."""
    payload = {
        "message": message,
        "thread_id": thread_id,
        "hitl_resume": hitl_resume,
    }
    with requests.post(
        STREAM_ENDPOINT, json=payload, stream=True, timeout=REQUEST_TIMEOUT
    ) as resp:
        resp.raise_for_status()
        for raw_line in resp.iter_lines():
            if raw_line:
                yield json.loads(raw_line)


def run_full_analysis(question: str, thread_id: str) -> list[dict]:
    """
    Drive the full agent session end-to-end.

    On every HITL SQL-submission interrupt the test auto-approves so it can
    proceed without human intervention.  Returns every event emitted across
    all stream passes in chronological order.
    """
    all_events: list[dict] = []
    current_message: str = question
    hitl_resume = None

    while True:
        for event in _iter_stream(current_message, thread_id, hitl_resume=hitl_resume):
            all_events.append(event)
            render_type = event.get("render_type")

            if render_type == "error":
                raise RuntimeError(f"Agent returned error: {event.get('message')}")

            if render_type == "done":
                return all_events

            if render_type == "hitl_interrupt":
                # Agent submitted SQL and is waiting for approval → auto-approve
                hitl_resume = {"approved": True}
                current_message = ""
                break  # restart the while loop with the resume payload

    return all_events  # unreachable, but satisfies type checkers


def _parse_text_table(text: str) -> list[dict]:
    """
    Parse a PostgresClient plain-text table into a list of row dicts.

    The format produced by PostgresClient._format_table is:
        +--------+--------+
        | col1   | col2   |
        +--------+--------+
        | val1   | val2   |
        +--------+--------+
        (N rows)
    """
    pipe_lines = [line for line in text.splitlines() if line.startswith("|")]
    if not pipe_lines:
        return []

    columns = [cell.strip() for cell in pipe_lines[0].strip("|").split("|")]
    rows = []
    for line in pipe_lines[1:]:
        values = [cell.strip() for cell in line.strip("|").split("|")]
        if len(values) == len(columns):
            rows.append(dict(zip(columns, values)))
    return rows


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def analysis_session() -> dict:
    """
    Run the full analysis once per test module.

    Returns a dict with:
        events  – all NDJSON events collected
        done    – the "done" event
        results – the "results" event (may be None if agent did not produce SQL)
        rows    – parsed result rows (list of dicts)

    Skips all tests if the server is not reachable.
    """
    try:
        requests.get(f"{BASE_URL}/docs", timeout=3)
    except requests.exceptions.ConnectionError:
        pytest.skip(
            f"Server not reachable at {BASE_URL} — start it with: "
            "uvicorn server.fastapi_server:app --reload --port 4555"
        )

    thread_id = f"test-snqi-weather-{uuid.uuid4().hex[:8]}"
    try:
        events = run_full_analysis(QUESTION, thread_id)
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "model unloaded" in msg or "model not found" in msg or "503" in msg:
            pytest.skip(f"LLM model is not loaded in LM Studio — load a model and retry. ({exc})")
        raise

    done_event = next((e for e in events if e.get("render_type") == "done"), None)

    # ── Path A: agent used submit → HITL approval → results event ────────────
    results_event = next((e for e in events if e.get("render_type") == "results"), None)

    # ── Path B: agent used execute directly (no HITL submit) ─────────────────
    # Collect every SQL string the agent executed and the ToolMessage that
    # followed it, so we can find the final SNQI query result.
    executed_sqls: list[str] = []
    tool_message_contents: list[str] = []
    for event in events:
        if event.get("render_type") != "message":
            continue
        if event.get("tool_calls"):
            for tc in event["tool_calls"]:
                if tc.get("name") == "execute":
                    executed_sqls.append(tc["args"].get("sql", ""))
        if event.get("type") == "ToolMessage":
            tool_message_contents.append(event.get("content", ""))

    # Build rows: prefer the results event, fall back to the last ToolMessage
    # whose parsed table contains ALL expected result columns.
    rows: list[dict] = []
    effective_sql: str | None = (done_event or {}).get("final_sql")

    if results_event and results_event.get("data"):
        rows = _parse_text_table(results_event["data"])
    else:
        for content in reversed(tool_message_contents):
            parsed = _parse_text_table(content)
            if parsed and EXPECTED_COLUMNS.issubset(set(parsed[0].keys())):
                rows = parsed
                results_event = {"render_type": "results_inferred", "data": content}
                break

    if not effective_sql and executed_sqls:
        effective_sql = executed_sqls[-1]

    return {
        "events": events,
        "done": done_event,
        "results": results_event,
        "rows": rows,
        "effective_sql": effective_sql,
    }


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------


class TestSNQIWeatherViaAPI:
    """SNQI-by-weather-condition analysis via the data-analysis streaming API."""

    def test_session_completes_without_error(self, analysis_session):
        """Stream must not emit any error events."""
        error_events = [
            e for e in analysis_session["events"] if e.get("render_type") == "error"
        ]
        assert not error_events, f"Agent emitted errors: {error_events}"

    def test_done_event_received(self, analysis_session):
        """Stream must end with a 'done' event."""
        assert analysis_session["done"] is not None, (
            "No 'done' event received — stream may have timed out or crashed."
        )

    def test_final_sql_present(self, analysis_session):
        """The agent must have produced a SQL query (via submit or execute)."""
        sql = analysis_session["effective_sql"] or ""
        assert sql.strip(), (
            "No SQL was produced — the agent did not execute or submit any query."
        )

    def test_results_event_present(self, analysis_session):
        """The agent must have produced query results (via submit or execute)."""
        assert analysis_session["results"] is not None, (
            "No result data found — SQL was not executed or results could not be parsed."
        )

    def test_results_have_no_execution_error(self, analysis_session):
        """The 'results' event must not carry a SQL execution error."""
        results = analysis_session["results"]
        assert results is not None
        exec_error = results.get("error")
        assert not exec_error, f"SQL execution error: {exec_error}"

    def test_results_contain_expected_columns(self, analysis_session):
        """Result rows must include all four expected output columns."""
        rows = analysis_session["rows"]
        assert rows, "No rows parsed from results — check plain-text table format."
        actual_columns = set(rows[0].keys())
        missing = EXPECTED_COLUMNS - actual_columns
        assert not missing, (
            f"Missing columns in result: {missing}. Got: {actual_columns}"
        )

    def test_sorted_by_avg_snqi_descending(self, analysis_session):
        """Rows must be ordered by avg_snqi DESC."""
        rows = analysis_session["rows"]
        assert rows, "No rows to check sort order."
        averages = [float(row["avg_snqi"]) for row in rows]
        assert averages == sorted(averages, reverse=True), (
            f"Rows are not sorted DESC by avg_snqi. Got: {averages}"
        )

    def test_only_analyzable_signals_included(self, analysis_session):
        """All avg_snqi and median_snqi values must be positive (SNQI > 0)."""
        rows = analysis_session["rows"]
        assert rows, "No rows to validate."
        for row in rows:
            assert float(row["avg_snqi"]) > 0, (
                f"avg_snqi ≤ 0 for weather='{row.get('weather_condition')}': {row['avg_snqi']}"
            )
            assert float(row["median_snqi"]) > 0, (
                f"median_snqi ≤ 0 for weather='{row.get('weather_condition')}': {row['median_snqi']}"
            )

    def test_signal_counts_are_positive(self, analysis_session):
        """Every weather group must have at least one analyzable signal."""
        rows = analysis_session["rows"]
        assert rows, "No rows to validate."
        for row in rows:
            assert int(row["analyzable_signal_count"]) > 0, (
                f"Zero analyzable signals for weather='{row.get('weather_condition')}'"
            )

    def test_weather_conditions_are_unique(self, analysis_session):
        """Each weather condition must appear exactly once (GROUP BY guarantee)."""
        rows = analysis_session["rows"]
        conditions = [row["weather_condition"] for row in rows]
        assert len(conditions) == len(set(conditions)), (
            f"Duplicate weather conditions in result: {conditions}"
        )

    def test_print_results(self, analysis_session):
        """Print all events and the result table for manual inspection (always passes)."""
        rows = analysis_session["rows"]
        sql = analysis_session["effective_sql"]

        print(f"\neffective_sql:\n{sql or 'N/A'}\n")

        if not rows:
            print("(no result rows to display)")
            assert True
            return

        col_w = 25
        header = (
            f"{'Weather Condition':<{col_w}}"
            f"{'Avg SNQI':>14}"
            f"{'Median SNQI':>14}"
            f"{'Count':>10}"
        )
        divider = "-" * len(header)
        print(divider)
        print(header)
        print(divider)
        for row in rows:
            print(
                f"{row.get('weather_condition', ''):<{col_w}}"
                f"{float(row['avg_snqi']):>14.4f}"
                f"{float(row['median_snqi']):>14.4f}"
                f"{int(row['analyzable_signal_count']):>10}"
            )
        print(divider)
        assert True
