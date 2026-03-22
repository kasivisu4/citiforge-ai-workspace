"""
server/lib/agent.py – LangGraph ReAct agent for data analysis.

Graph topology
--------------

    START → [agent] → (tool call?) → [tools] → [agent] → …
                   ↘ no tool call → END
                                ↘ patience = 0 or finished → END

HITL tools (ask / submit) interrupt the graph so the frontend can render
the appropriate widget.  The caller resumes the graph with:

    from langgraph.types import Command
    agent.invoke(Command(resume={"approved": True}), config=config)

Usage
-----
    from langchain_openai import ChatOpenAI
    from langgraph.checkpoint.memory import MemorySaver

    from server.db.postgres import PostgresClient
    from server.lib.agent import create_data_analysis_agent
    from server.lib.tools import DBToolContext

    llm   = ChatOpenAI(model="gpt-4o")
    graph = create_data_analysis_agent(llm, checkpointer=MemorySaver())

    ctx = DBToolContext.from_data_dir(db=PostgresClient(dsn="postgresql://..."))
    config = {
        "configurable": {
            "thread_id": "session-abc",
            "db_context": ctx,
        }
    }

    initial_state = {
        "messages": [{"role": "user", "content": "Which observatory has the best seeing?"}],
        "patience_remaining": 10.0,
        "patience_total": 10.0,
        "finished": False,
        "final_sql": None,
    }

    for event in graph.stream(initial_state, config=config, stream_mode="values"):
        print(event)
"""

from __future__ import annotations

from typing import Annotated, Any, Dict, Literal, Optional

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt
from typing_extensions import TypedDict

from server.lib.prompts import TemplateReActUserBirdInteract
from server.lib.tools import ALL_TOOLS, DB_TOOLS, HITL_TOOLS

# ── Constants ─────────────────────────────────────────────────────────────────

_HITL_TOOL_NAMES: set[str] = {t.name for t in HITL_TOOLS}

_PATIENCE_COST: Dict[str, float] = {
    "execute": 1.0,
    "get_schema": 1.0,
    "get_all_column_meanings": 1.0,
    "get_column_meaning": 0.5,
    "get_all_external_knowledge_names": 0.5,
    "get_knowledge_definition": 0.5,
    "get_all_knowledge_definitions": 1.0,
    "ask": 2.0,
    "submit": 3.0,
}


# ── Graph state ───────────────────────────────────────────────────────────────


class AgentState(TypedDict):
    """Mutable state passed between every node in the graph."""

    messages: Annotated[list, add_messages]
    patience_remaining: float
    patience_total: float
    finished: bool
    final_sql: Optional[str]


# ── Agent node ────────────────────────────────────────────────────────────────


def _make_agent_node(llm: BaseChatModel, language: str, setting: str):
    """
    Return a node function that prepends the system prompt and calls the LLM.
    The LLM has ALL_TOOLS bound so it can only respond via tool calls.
    """
    system_msg = SystemMessage(
        content=TemplateReActUserBirdInteract(
            language=language, setting=setting
        ).get_init_msg()
    )
    # tool_choice="required" instructs the API to always emit at least one
    # tool call, preventing reasoning models from returning an empty response.
    try:
        llm_with_tools = llm.bind_tools(ALL_TOOLS, tool_choice="any")
    except Exception:
        # Fall back for backends that don't support tool_choice
        llm_with_tools = llm.bind_tools(ALL_TOOLS)

    def agent_node(state: AgentState, config: RunnableConfig) -> Dict[str, Any]:
        response = llm_with_tools.invoke(
            [system_msg] + state["messages"], config=config
        )
        return {"messages": [response]}

    return agent_node


# ── Tool node ─────────────────────────────────────────────────────────────────


def _make_tool_node():
    """
    Return a node function that:
      • Executes DB tools via LangGraph's ToolNode.
      • Handles HITL tools by suspending the graph with interrupt() and
        resuming once the frontend returns the user's response.
      • Deducts patience and appends a system note to every tool result.
    """
    _db_tool_node = ToolNode(DB_TOOLS)

    # These tools produce the same result every time; calling them more than
    # once just wastes patience without adding new information.
    _ONE_SHOT_TOOLS: set[str] = {"get_schema", "get_all_external_knowledge_names"}

    def _prior_tool_results(messages: list, tool_name: str) -> list[str]:
        """Return content of all previous ToolMessages for *tool_name*."""
        return [
            m.content
            for m in messages
            if isinstance(m, ToolMessage) and getattr(m, "name", None) == tool_name
        ]

    def tool_node(state: AgentState, config: RunnableConfig) -> Dict[str, Any]:
        last_msg = state["messages"][-1]

        # Only process if the last message has tool calls
        if not isinstance(last_msg, AIMessage) or not last_msg.tool_calls:
            return {}

        # Process one tool call at a time (ReAct pattern)
        tool_call = last_msg.tool_calls[-1]
        tool_name: str = tool_call["name"]
        tool_call_id: str = tool_call["id"]

        # Deduct patience
        cost = _PATIENCE_COST.get(tool_name, 0.0)
        new_patience = max(0.0, state["patience_remaining"] - cost)
        patience_note = (
            f"\n[SYSTEM NOTE: Remaining user patience: "
            f"{new_patience}/{state['patience_total']}]"
        )

        updates: Dict[str, Any] = {"patience_remaining": new_patience}

        # ── Guard: one-shot tools return cached result on re-call ─────────
        if tool_name in _ONE_SHOT_TOOLS:
            prior = _prior_tool_results(state["messages"], tool_name)
            if prior:
                tool_msg = ToolMessage(
                    content=(
                        f"[INFO] {tool_name} was already called. "
                        f"The result is already in your observation history — "
                        f"you do not need to call it again. "
                        f"Review what you have collected so far and decide the next action."
                        + patience_note
                    ),
                    tool_call_id=tool_call_id,
                    name=tool_name,
                )
                updates["messages"] = [tool_msg]
                if new_patience <= 0:
                    updates["finished"] = True
                return updates

        if tool_name in _HITL_TOOL_NAMES:
            # ── HITL: suspend graph for user clarification (only 'ask') ────
            human_response = interrupt(
                {
                    "tool": tool_name,
                    "tool_call_id": tool_call_id,
                    **tool_call["args"],
                }
            )
            response_content = (
                human_response
                if isinstance(human_response, str)
                else str(human_response)
            )
            tool_msg = ToolMessage(
                content=response_content + patience_note,
                tool_call_id=tool_call_id,
                name=tool_name,
            )
            updates["messages"] = [tool_msg]

        elif tool_name == "submit":
            # ── Terminal tool: record final SQL and end session immediately ─
            sql = tool_call["args"].get("sql", "")
            tool_msg = ToolMessage(
                content=f"SQL submitted: {sql}" + patience_note,
                tool_call_id=tool_call_id,
                name=tool_name,
            )
            updates["messages"] = [tool_msg]
            updates["finished"] = True
            updates["final_sql"] = sql

        else:
            # ── DB tool: delegate to ToolNode ─────────────────────────────
            result = _db_tool_node.invoke(state, config=config)
            tool_messages: list = result.get("messages", [])

            # Append patience note (+ state summary for KB lookups) to last tool message
            if tool_messages:
                last_tool_msg = tool_messages[-1]
                state_note = ""
                if tool_name == "get_knowledge_definition":
                    # Build a list of KB terms already fetched from message history.
                    fetched_kb: list[str] = []
                    for msg in state["messages"]:
                        if (
                            isinstance(msg, ToolMessage)
                            and getattr(msg, "name", None) == "get_knowledge_definition"
                        ):
                            for am in state["messages"]:
                                if isinstance(am, AIMessage):
                                    for tc in am.tool_calls or []:
                                        if tc.get("id") == msg.tool_call_id:
                                            kn = tc.get("args", {}).get(
                                                "knowledge_name", ""
                                            )
                                            if (
                                                kn
                                                and "No knowledge definition found"
                                                not in str(msg.content)
                                            ):
                                                fetched_kb.append(kn)

                    result_text = str(last_tool_msg.content)
                    if "No knowledge definition found" in result_text:
                        # Inject valid names list to help the model correct the name.
                        valid_names = ""
                        for msg in state["messages"]:
                            if (
                                isinstance(msg, ToolMessage)
                                and getattr(msg, "name", None)
                                == "get_all_external_knowledge_names"
                            ):
                                valid_names = msg.content.split("[SYSTEM NOTE")[
                                    0
                                ].strip()
                                break
                        state_note = (
                            f"\n[STATE] That name was not found. "
                            f"You MUST use an EXACT name from get_all_external_knowledge_names. "
                            f"Available names:\n{valid_names}\n"
                            f"Already fetched definitions for: {fetched_kb if fetched_kb else 'none yet'}. "
                            f"Pick the correct exact name from the list above."
                        )
                    else:
                        has_schema = any(
                            isinstance(msg, ToolMessage)
                            and getattr(msg, "name", None) == "get_schema"
                            for msg in state["messages"]
                        )
                        fetched_kb.append(tool_call["args"].get("knowledge_name", ""))
                        state_note = (
                            f"\n[STATE] Collected so far: "
                            f"schema={'yes' if has_schema else 'no'}, "
                            f"KB definitions retrieved: {fetched_kb}. "
                            f"If you have all the formulas you need, write the SQL and call execute()."
                        )
                tool_messages[-1] = ToolMessage(
                    content=str(last_tool_msg.content) + state_note + patience_note,
                    tool_call_id=last_tool_msg.tool_call_id,
                    name=getattr(last_tool_msg, "name", None),
                )
            updates["messages"] = tool_messages

        # Out of patience → end the session
        if new_patience <= 0:
            updates["finished"] = True

        return updates

    return tool_node


# ── Routing ───────────────────────────────────────────────────────────────────


def _route_after_agent(state: AgentState) -> Literal["tools", "__end__"]:
    if state.get("finished"):
        return END
    last_msg = state["messages"][-1]
    if isinstance(last_msg, AIMessage) and last_msg.tool_calls:
        return "tools"
    return END


def _route_after_tools(state: AgentState) -> Literal["agent", "__end__"]:
    if state.get("finished") or state.get("patience_remaining", 1.0) <= 0:
        return END
    return "agent"


# ── Graph factory ─────────────────────────────────────────────────────────────


def create_data_analysis_agent(
    llm: BaseChatModel,
    language: str = "PostgreSQL",
    setting: str = "PostgreSQL",
    checkpointer=None,
):
    """
    Build and compile the data-analysis ReAct graph.

    Parameters
    ----------
    llm:
        Any LangChain chat model that supports tool/function calling.
    language:
        Label used in the system prompt (default "PostgreSQL").
    setting:
        Environment description used in the system prompt.
    checkpointer:
        LangGraph checkpointer for session persistence.
        Use ``MemorySaver()`` for in-process testing or a Postgres/Redis
        checkpointer for production.

    Returns
    -------
    Compiled LangGraph ``CompiledGraph`` runnable.
    """
    builder = StateGraph(AgentState)

    builder.add_node("agent", _make_agent_node(llm, language, setting))
    builder.add_node("tools", _make_tool_node())

    builder.set_entry_point("agent")
    builder.add_conditional_edges(
        "agent",
        _route_after_agent,
        {"tools": "tools", END: END},
    )
    builder.add_conditional_edges(
        "tools",
        _route_after_tools,
        {"agent": "agent", END: END},
    )

    return builder.compile(checkpointer=checkpointer)
