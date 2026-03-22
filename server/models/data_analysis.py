"""
server/models/data_analysis.py – Pydantic models for the data-analysis agent.

These models represent the structured output that LangGraph expects from the
ReAct agent at each step. Bind them with:

    from server.models.data_analysis import ReActStep
    structured_llm = llm.with_structured_output(ReActStep)
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field


# ── Action input payloads ─────────────────────────────────────────────────────


class ExecuteInput(BaseModel):
    sql: str = Field(..., description="PSQL string to execute against the database.")


class GetColumnMeaningInput(BaseModel):
    table_name: str = Field(..., description="Table that owns the column.")
    column_name: str = Field(..., description="Column whose meaning is requested.")


class GetKnowledgeDefinitionInput(BaseModel):
    knowledge_name: str = Field(..., description="Name of the external knowledge item.")


# ── HITL payload helpers (User interaction) ───────────────────────────────────


class HITLOptionInput(BaseModel):
    """A single selectable option rendered in a binary or options HITL widget."""

    id: str = Field(..., description="Unique identifier for this option.")
    label: str = Field(..., description="Human-readable label shown in the frontend.")
    description: Optional[str] = Field(None, description="Optional extra detail.")


class HITLFieldInput(BaseModel):
    """A single form field rendered inside a form HITL widget."""

    name: str = Field(..., description="Field key used in the submitted payload.")
    label: str = Field(..., description="Human-readable label shown next to the field.")
    type: Literal["text", "number", "boolean", "select", "textarea"] = Field(
        ..., description="Input type rendered by the frontend."
    )
    required: bool = Field(False)
    options: Optional[List[HITLOptionInput]] = Field(
        None, description='Choices for "select" type fields.'
    )
    default: Optional[Any] = Field(None)


class AskInput(BaseModel):
    """Payload for the 'ask' action – rendered as a HITL widget in the frontend."""

    question: str = Field(
        ..., description="Single clarifying question shown as the HITL title/message."
    )
    hitl_type: Literal["binary", "options", "form"] = Field(
        ...,
        description=(
            "HITL widget type: "
            "'binary' for yes/no, "
            "'options' for a labelled list, "
            "'form' for typed input fields."
        ),
    )
    hitl_options: Optional[List[HITLOptionInput]] = Field(
        None, description="Choices to display for binary or options widgets."
    )
    hitl_fields: Optional[List[HITLFieldInput]] = Field(
        None, description="Form fields to display for form widgets."
    )


class SubmitInput(BaseModel):
    """Payload for the 'submit' action – rendered as an approve/reject HITL form."""

    sql: str = Field(
        ..., description="Final SQL query presented to the user for approval."
    )


# ── Core structured-output model ──────────────────────────────────────────────


class ReActStep(BaseModel):
    """
    One turn of the ReAct loop.

    The LLM must populate all four fields.  ``action_input`` is a plain dict
    so it can carry the payload for any action without requiring a discriminated
    union at the top level – graph nodes validate the contents further using the
    specific input models above.
    """

    thought: str = Field(
        ...,
        description="The agent's reasoning about the current state and chosen next action.",
    )
    interaction_object: Literal["Environment", "User"] = Field(
        ...,
        description="Which party the agent is acting on: the DB environment or the human user.",
    )
    action: Literal[
        "execute",
        "get_schema",
        "get_all_column_meanings",
        "get_column_meaning",
        "get_all_external_knowledge_names",
        "get_knowledge_definition",
        "get_all_knowledge_definitions",
        "ask",
        "submit",
    ] = Field(..., description="The action to take this turn.")
    action_input: Dict[str, Any] = Field(
        default_factory=dict,
        description="Key/value arguments for the chosen action. Empty dict for no-input actions.",
    )


# ── Observation wrapper ───────────────────────────────────────────────────────


class ActionObservation(BaseModel):
    """Result returned to the agent after an action is executed."""

    action: str
    output: str = Field(
        ..., description="Raw string output from the environment or user."
    )
    patience_remaining: Optional[float] = Field(
        None, description="Remaining user patience after this action."
    )
    patience_total: Optional[float] = Field(None, description="Total patience budget.")


# ── Session state ─────────────────────────────────────────────────────────────


class DataAnalysisSessionState(BaseModel):
    """
    Full mutable state passed between LangGraph nodes for one analysis session.
    """

    question: str = Field(..., description="Original user question.")
    history: list[Dict[str, Any]] = Field(
        default_factory=list,
        description="Ordered list of ReActStep + ActionObservation pairs.",
    )
    patience_remaining: float = Field(10.0, description="Current patience budget.")
    patience_total: float = Field(10.0, description="Starting patience budget.")
    final_sql: Optional[str] = Field(None, description="Accepted SQL once submitted.")
    finished: bool = Field(False, description="True when the session has ended.")
