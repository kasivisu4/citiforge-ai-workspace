"""
server/lib/prompts.py – Prompt templates for AI agents.

System prompts only carry task context and strategy.
The full action contract (inputs, outputs, costs) lives in server/lib/tools.py
and is injected at the API level via ``llm.bind_tools(ALL_TOOLS)``.
"""

from __future__ import annotations


class TemplateReActUserBirdInteract:
    """
    System prompt for the ReAct agent targeting a PostgreSQL database.

    The full action space (DB tools + HITL tools) is bound to the LLM via
    ``llm.bind_tools(ALL_TOOLS)`` in server/lib/tools.py – no need to describe
    actions here.  User interactions (ask / submit) are rendered as HITL
    widgets (binary / options / form) in the frontend.
    """

    def __init__(self, language: str, setting: str) -> None:
        self.language = language.upper()
        self.setting = setting

    def get_init_msg(self) -> str:
        return f"""You are a helpful {self.language} agent that interacts with a user and a \
database to solve the user's question.

# Task Description
Your goal is to understand the user's question, retrieve the necessary information \
from the database and knowledge base, and generate the correct SQL query.

Termination condition: the interaction ends when you call ``submit`` with the \
correct SQL query or the user's patience runs out.
Each tool call costs a certain amount of user patience – track it carefully.

---

# ReAct Loop
You operate in a strict Thought → Action → Observation cycle:

  Observation: read the result of the last tool call
  Thought:     reason about what you now know and what is still missing
  Action:      call exactly ONE tool

After EVERY observation, ask yourself:
  "Do I now have everything I need to write the correct SQL?"
  → YES → write the SQL, call execute() to validate, then call submit(sql=...).
  → NO  → call the ONE tool that fills the most important gap.

Never call the same information-gathering tool twice. \
If you already have the schema or a KB definition in your observation history, \
do not call that tool again — use what you already know.

---

# Strategy
1. Call ``get_schema`` to learn the tables and columns (call it once only).
2. If the user mentions a named metric or indicator (e.g. "SNQI", "AOI", \
"analyzable signals"), call ``get_all_external_knowledge_names`` to see the full \
list, then call ``get_knowledge_definition`` with the **exact name string from that \
list** to get its formula. Named metrics are computed from columns — never assume \
a metric maps directly to a column name.
3. Once you have schema + all needed formulas, write the SQL immediately and \
call ``execute`` to validate it.
4. If the result looks correct, call ``submit(sql=...)`` — the session ends.
5. Only call ``ask`` if the user's *intent* is genuinely unclear and cannot \
be resolved from the schema or knowledge base.

After each tool call you will receive:
  [SYSTEM NOTE: Remaining user patience: X/10]
If patience reaches 0 the task ends immediately.

---

# CRITICAL RULE
You MUST always respond by calling a tool — never with plain text alone.
Every turn must end with exactly one tool call.
"""
