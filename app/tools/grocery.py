"""DOMIQ grocery tools (T6): preview and execute a shared grocery-list command.

DOMIQ owns the list, the household mapping and the validation: these tools never compute an
item, never pick among candidates and never send an app user id. ``preview_grocery_command`` is
read-only; ``execute_grocery_intent`` writes to a list another household member shares, so it is
REVERSIBLE — audited in the ledger but without an approval tap, because the product requires an
add to apply immediately.

The idempotency key is derived from the Telegram ``update_id`` (``app/logging_config.py``): a
retry of the same message replays DOMIQ's stored result instead of adding the item twice.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from app.errors import AssistantError
from app.integrations.domiq import DomIQClient
from app.logging_config import current_update_id
from app.policy.risk import RiskLevel
from app.tools.base import ToolResult
from app.tools.registry import ToolSpec

_ALLOWED_INTENTS = frozenset({"add", "remove", "mark_purchased", "list"})


class PreviewArgs(BaseModel):
    text: str = Field(
        min_length=3,
        max_length=2000,
        description="The user's own grocery sentence, unchanged.",
    )


class ExecuteArgs(BaseModel):
    intent: dict[str, Any] = Field(
        description=(
            "The exact `intent` object returned by preview_grocery_command, unchanged. Never "
            "build one from scratch and never edit a quantity, a unit or a name."
        ),
    )


def _failure(exc: AssistantError) -> ToolResult[Any]:
    detail = exc.detail
    details = getattr(exc, "details", None)
    if details:
        detail = "; ".join(str(item) for item in details[:3]) or detail
    return ToolResult.failure(
        exc.code,
        message_key=exc.message_key,
        detail=detail,
        api_code=getattr(exc, "api_code", None),
        request_id=getattr(exc, "request_id", None),
    )


def _invalid_intent(reason: str) -> ToolResult[Any]:
    return ToolResult.failure(
        "invalid_grocery_intent",
        message_key="error.domiq_invalid_intent",
        detail=reason,
    )


def _check_intent(intent: Any) -> str | None:
    """Return a reason when the intent cannot be sent, or ``None`` when it is plausible.

    DOMIQ re-validates everything; this only stops a malformed object from leaving the process.
    """

    if not isinstance(intent, dict):
        return "intent is not an object"
    kind = intent.get("type")
    if not isinstance(kind, str) or kind not in _ALLOWED_INTENTS:
        return f"unsupported intent type {kind!r}"
    if kind == "add":
        items = intent.get("items")
        if not isinstance(items, list) or not items:
            return "add needs a non-empty items array"
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                return "every added item needs a name"
            if not item.get("name", "").strip():
                return "every added item needs a name"
        return None
    if kind in {"remove", "mark_purchased"}:
        name = intent.get("name")
        if not isinstance(name, str) or not name.strip():
            return f"{kind} needs a name"
    return None


def _idempotency_key() -> str:
    update_id = current_update_id()
    if update_id is not None:
        return f"tg:{update_id}"
    # No Telegram update in scope (local invocation or a test). A fresh key is the only safe
    # choice: reusing a constant would replay another action's stored result.
    return f"tg:{uuid.uuid4().hex}"


@dataclass
class GroceryTools:
    client: DomIQClient

    async def preview_grocery_command(
        self, *, user_id: int, args: PreviewArgs, **_: Any
    ) -> ToolResult[Any]:
        try:
            data = await self.client.preview(user_id, args.text)
        except AssistantError as exc:
            return _failure(exc)

        candidates = data.get("candidates")
        return ToolResult.success(
            {
                "summary": data.get("summary"),
                "needs_clarification": bool(data.get("needs_clarification")),
                "intent": data["intent"],
                "candidates": candidates if isinstance(candidates, list) else [],
                "message": data.get("message"),
            }
        )

    async def execute_grocery_intent(
        self, *, user_id: int, args: ExecuteArgs, **_: Any
    ) -> ToolResult[Any]:
        reason = _check_intent(args.intent)
        if reason is not None:
            return _invalid_intent(reason)

        try:
            data = await self.client.execute(
                user_id, args.intent, idempotency_key=_idempotency_key()
            )
        except AssistantError as exc:
            return _failure(exc)

        return ToolResult.success(
            {
                "action": data.get("action"),
                "message": data.get("message"),
                "items": data.get("items"),
                "counts": data.get("counts"),
            }
        )


def specs(tools: GroceryTools) -> list[ToolSpec]:
    return [
        ToolSpec(
            name="preview_grocery_command",
            description=(
                "Parse a shared-household grocery command from the user's own sentence, without "
                "writing anything. Returns the intent DOMIQ understood, a summary and "
                "needs_clarification. If needs_clarification is false, call "
                "execute_grocery_intent with that intent; if it is true, ask the user which item "
                "they mean (show the candidates) and do not execute. Errors: domiq_unmapped "
                "means this Telegram account is not linked to a household member yet — ask the "
                "household admin to link it; domiq_auth is a deployment fault, tell the user it "
                "is not something the chat can fix."
            ),
            args_model=PreviewArgs,
            risk_level=RiskLevel.READ,
            timeout_seconds=15.0,
            handler=tools.preview_grocery_command,
        ),
        ToolSpec(
            name="execute_grocery_intent",
            description=(
                "Apply a previewed command to the household's shared grocery list in DOMIQ. "
                "Pass the intent returned by preview_grocery_command unchanged. Adds apply "
                "immediately, so only call it when preview said needs_clarification was false. "
                "Reply to the user in Spanish, using the action, items and counts rather than "
                "the API's English `message`. Errors: domiq_ambiguous means several items match "
                "— ask which one; domiq_not_found means nothing on the list matches; "
                "domiq_conflict means the same command was already being applied."
            ),
            args_model=ExecuteArgs,
            risk_level=RiskLevel.REVERSIBLE,
            timeout_seconds=20.0,
            handler=tools.execute_grocery_intent,
        ),
    ]


__all__ = [
    "ExecuteArgs",
    "GroceryTools",
    "PreviewArgs",
    "specs",
]
