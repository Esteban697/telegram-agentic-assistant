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

from app.errors import AssistantError, DomIQAmbiguous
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
            "The structured command, built from what the user said. Shapes: "
            "{'type': 'add', 'items': [{'name': '<as the user said it>', 'quantity': 2, "
            "'unit': 'carton', 'note': null}]}; "
            "{'type': 'remove', 'name': '<as the user said it>', 'item_id': null}; "
            "{'type': 'mark_purchased', 'name': '<as the user said it>', 'item_id': null}; "
            "{'type': 'list'}. Keep names in the words the user used. Use exactly the quantities, "
            "units and names the user gave (common units: item, pack, box, bag, bottle, can, "
            "carton, kg, g, l, ml); never invent, round or normalise a quantity the user did not "
            "say. For a remove or mark_purchased the user has already narrowed down by unit, "
            "append that unit token verbatim to the name — '<name> pack' — using one of the "
            "tokens above and never a translation of the user's word; or set item_id from a "
            "candidate you can still see in this turn."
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
        except DomIQAmbiguous as exc:
            # Several items match. Nothing was written (DOMIQ guarantees it), and the model can
            # only act on the candidates if they come back as data: a failure carries just its
            # error code. So this is a successful call whose outcome needs a question.
            candidates = [item for item in exc.details if isinstance(item, dict)]
            return ToolResult.success(
                {
                    "needs_clarification": True,
                    "candidates": candidates,
                    "message": exc.detail,
                }
            )
        except AssistantError as exc:
            return _failure(exc)

        return ToolResult.success(
            {
                "action": data.get("action"),
                "message": data.get("message"),
                "items": data.get("items"),
                "counts": data.get("counts"),
                # DOMIQ reports a repeat check-off as success rather than an error; the flag lets
                # the model say "ya estaba" instead of implying something changed.
                "already_purchased": bool(data.get("already_purchased")),
            }
        )


def specs(tools: GroceryTools) -> list[ToolSpec]:
    return [
        ToolSpec(
            name="execute_grocery_intent",
            description=(
                "Apply a grocery command to the household's shared list in DOMIQ. This is the "
                "primary grocery tool: read the user's own sentence — Spanish is fine — and "
                "build the intent yourself; do not call preview_grocery_command for it. Adds "
                "apply immediately, so execute in the same turn, without asking for "
                "confirmation, when the request is clear. Reply in Spanish from the action, "
                "items and counts; do not echo the API's English `message`. If the result has "
                "needs_clarification, ask which candidate the user means. On the next message, "
                "call again with the unit token appended to the name — '<name> pack' — using the "
                "token itself, not a translation of the user's word, because tool results do not "
                "survive between turns and item_id is only available in the same turn. If the "
                "result has already_purchased: true, say it was already checked off — do not "
                "claim it changed now. "
                "Errors: domiq_unmapped "
                "means this Telegram account is not linked to a household member — ask the "
                "household admin to link it; domiq_not_found means nothing on the list matches; "
                "domiq_conflict means the same command was already being applied; domiq_auth is "
                "a deployment fault, not something the chat can fix."
            ),
            args_model=ExecuteArgs,
            risk_level=RiskLevel.REVERSIBLE,
            timeout_seconds=20.0,
            handler=tools.execute_grocery_intent,
        ),
        ToolSpec(
            name="preview_grocery_command",
            description=(
                "Optional. Ask DOMIQ to parse a grocery sentence and show what it understood, "
                "without writing. Its deterministic parser understands English command phrasing "
                "('add two oat milks and coffee'), not Spanish, so a Spanish sentence comes back "
                "as one bogus item. Use it only to inspect how DOMIQ would parse an English "
                "phrase; for a request from the user, build the intent and call "
                "execute_grocery_intent instead."
            ),
            args_model=PreviewArgs,
            risk_level=RiskLevel.READ,
            timeout_seconds=15.0,
            handler=tools.preview_grocery_command,
        ),
    ]


__all__ = [
    "ExecuteArgs",
    "GroceryTools",
    "PreviewArgs",
    "specs",
]
