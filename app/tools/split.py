"""SplitTogether tools (T5): text-only expenses, confirmation, cancellation and linking.

The image path calls :class:`~app.services.split_flow.SplitFlow` directly; these tools are how
the same flow is reached from a typed message. Nothing here computes a share, and only
``confirm_split_expense`` is level 2 — it is the only call that can create an expense.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel, Field

from app.errors import AssistantError
from app.policy.risk import RiskLevel
from app.services.split_flow import PreparedExpense, SplitFlow
from app.services.split_intent import Clarification
from app.tools.base import ToolResult
from app.tools.registry import ToolSpec

QuestionRenderer = Callable[[str, dict[str, Any]], str]
CreatedRenderer = Callable[..., str]


class EmptyArgs(BaseModel):
    pass


class PrepareArgs(BaseModel):
    text: str = Field(
        min_length=3,
        max_length=2000,
        description="The user's own sentence describing the expense, unchanged.",
    )


class ConfirmArgs(BaseModel):
    draft_id: str = Field(min_length=8, max_length=64)
    digest: str = Field(min_length=8, max_length=64)


class CancelArgs(BaseModel):
    draft_id: str = Field(min_length=8, max_length=64)


class LinkArgs(BaseModel):
    token: str = Field(min_length=8, max_length=200)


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


@dataclass
class SplitTools:
    flow: SplitFlow
    render_question: QuestionRenderer
    render_created: CreatedRenderer

    async def get_split_context(self, *, user_id: int, **_: Any) -> ToolResult[Any]:
        try:
            context = await self.flow.context(user_id)
        except AssistantError as exc:
            return _failure(exc)
        return ToolResult.success(
            {
                "linked_user": context.telegram_linked_user.display_name,
                "groups": [
                    {
                        "name": group.name,
                        "currency": group.currency,
                        "members": [member.name for member in group.members],
                        "presets": [preset.name for preset in group.presets],
                    }
                    for group in context.groups
                ],
            }
        )

    async def prepare_split_expense(
        self, *, user_id: int, args: PrepareArgs, **_: Any
    ) -> ToolResult[Any]:
        try:
            prepared = await self.flow.prepare(telegram_user_id=user_id, text=args.text)
        except AssistantError as exc:
            return _failure(exc)

        if isinstance(prepared, Clarification):
            question = self.render_question(prepared.key, prepared.params)
            return ToolResult.success(
                {"question": question, "needs_clarification": True}
            )

        assert isinstance(prepared, PreparedExpense)
        return ToolResult.success(
            {
                "draft_id": prepared.draft_id,
                "digest": prepared.digest,
                "preview_text": prepared.preview_text,
                "needs_confirmation": True,
            }
        )

    async def confirm_split_expense(
        self, *, user_id: int, args: ConfirmArgs, **_: Any
    ) -> ToolResult[Any]:
        try:
            expense = await self.flow.confirm(
                telegram_user_id=user_id, draft_id=args.draft_id, digest=args.digest
            )
            context = await self.flow.context(user_id)
        except AssistantError as exc:
            return _failure(exc)

        group_name = next(
            (group.name for group in context.groups if group.id == expense.group_id),
            expense.group_id,
        )
        return ToolResult.success(
            {
                "created": True,
                "expense_id": expense.id,
                "summary": self.render_created(expense, group_name=group_name),
            }
        )

    async def link_split_account(
        self, *, user_id: int, args: LinkArgs, **_: Any
    ) -> ToolResult[Any]:
        try:
            await self.flow.link(telegram_user_id=user_id, token=args.token)
        except AssistantError as exc:
            return _failure(exc)
        return ToolResult.success({"linked": True})

    async def cancel_split_expense(
        self, *, user_id: int, args: CancelArgs, **_: Any
    ) -> ToolResult[Any]:
        try:
            draft = await self.flow.cancel(telegram_user_id=user_id, draft_id=args.draft_id)
        except AssistantError as exc:
            return _failure(exc)
        return ToolResult.success({"cancelled": draft.status == "cancelled"})


def specs(tools: SplitTools) -> list[ToolSpec]:
    def cached_preview(arguments: dict[str, Any]) -> str | None:
        draft_id = str(arguments.get("draft_id") or "")
        return tools.flow.cached_preview(draft_id)

    return [
        ToolSpec(
            name="get_split_context",
            description=(
                "List the user's SplitTogether groups, members and presets. Read-only. Call it "
                "before preparing a shared expense when the group or the people are unclear."
            ),
            args_model=EmptyArgs,
            risk_level=RiskLevel.READ,
            timeout_seconds=15.0,
            handler=tools.get_split_context,
        ),
        ToolSpec(
            name="prepare_split_expense",
            description=(
                "Prepare a shared expense in SplitTogether from the user's own sentence. Creates "
                "a server-side DRAFT (no money moves) and returns preview_text plus a draft_id "
                "and digest. Show preview_text verbatim, then call confirm_split_expense so the "
                "user can approve it. Use it for typed messages; photos go through the image "
                "pipeline."
            ),
            args_model=PrepareArgs,
            risk_level=RiskLevel.REVERSIBLE,
            timeout_seconds=30.0,
            handler=tools.prepare_split_expense,
        ),
        ToolSpec(
            name="confirm_split_expense",
            description=(
                "Commit a prepared SplitTogether draft. Requires the draft_id and digest returned "
                "by prepare_split_expense. This is the only call that creates the expense."
            ),
            args_model=ConfirmArgs,
            risk_level=RiskLevel.EXTERNAL,
            timeout_seconds=30.0,
            handler=tools.confirm_split_expense,
            preview=cached_preview,
        ),
        ToolSpec(
            name="cancel_split_expense",
            description="Discard a prepared SplitTogether draft. No expense is created.",
            args_model=CancelArgs,
            risk_level=RiskLevel.REVERSIBLE,
            timeout_seconds=15.0,
            handler=tools.cancel_split_expense,
        ),
        ToolSpec(
            name="link_split_account",
            description=(
                "Complete the Telegram ↔ SplitTogether link with the one-time token the user "
                "received in the SplitTogether web app."
            ),
            args_model=LinkArgs,
            risk_level=RiskLevel.REVERSIBLE,
            timeout_seconds=15.0,
            handler=tools.link_split_account,
        ),
    ]

__all__ = [
    "CancelArgs",
    "ConfirmArgs",
    "EmptyArgs",
    "LinkArgs",
    "PrepareArgs",
    "SplitTools",
    "specs",
]
