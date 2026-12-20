"""A misspelled tool name is a model error the model can fix, not a failed turn.

Observed live: the model called ``executes_grocery_intent`` and the whole turn became
"Hicimos algo inesperado" for the user, because the name was resolved outside the node's
``try``.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from app.agent.graph import ChatAgent
from app.policy.risk import RiskLevel
from app.tools.base import ToolResult
from app.tools.registry import ToolSpec, ToolRegistry


class _Args(BaseModel):
    pass


class _DummyModel:
    model = "dummy"


async def _noop(**_: Any) -> ToolResult[Any]:
    return ToolResult.success({})


def _agent() -> ChatAgent:
    registry = ToolRegistry(
        [
            ToolSpec(
                name="execute_grocery_intent",
                description="Apply a previewed command.",
                args_model=_Args,
                risk_level=RiskLevel.READ,
                handler=_noop,
            )
        ],
        # Never used on this path: the call is rejected before any ledger row is written.
        sessions=None,  # type: ignore[arg-type]
    )
    return ChatAgent(
        _DummyModel(),  # type: ignore[arg-type]
        system_prompt="",
        budget_seconds=5.0,
        registry=registry,
    )


def _state(tool_name: str) -> dict[str, Any]:
    return {
        "messages": [],
        "tool_calls": [{"tool_name": tool_name, "arguments": {}, "call_index": 0}],
        "tool_results": [],
        "thread_id": "thread-1",
        "turn": 1,
        "user_id": 1,
        "chat_id": 1,
    }


async def test_an_unknown_tool_is_reported_to_the_model_instead_of_raising() -> None:
    outcome = await _agent()._run_tools(_state("executes_grocery_intent"))

    assert outcome["tool_results"] == [
        {"tool_name": "executes_grocery_intent", "ok": False, "error_code": "unknown_tool"}
    ]
    message = outcome["messages"][0]
    assert message["role"] == "tool"
    assert "unknown_tool" in message["content"]


async def test_the_reply_names_the_tools_the_model_may_choose_from() -> None:
    outcome = await _agent()._run_tools(_state("nope"))

    content = outcome["messages"][0]["content"]
    assert "available tools:" in content
    assert "execute_grocery_intent" in content
