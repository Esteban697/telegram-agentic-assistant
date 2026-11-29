"""Orchestration for the shared-expense flow (T5): context → receipt → intent → draft.

The flow owns sequencing and the **preview digest**, and nothing else: rendering is injected
(the bot layer owns Spanish), the split maths belongs to SplitTogether's preview, and the model
only ever produces a candidate intent.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from app.errors import AssistantError
from app.integrations.splittogether import (
    AgentContext,
    CreatedExpense,
    ExpenseDraft,
    SplitTogetherClient,
)
from app.llm.protocols import ChatModel
from app.services.receipts import ReceiptExtraction, extract_receipt
from app.services.split_intent import (
    Clarification,
    ParsedIntent,
    ResolvedDraft,
    parse_intent,
    resolve_expense,
)

# render(draft, context, resolved) -> the exact text shown before confirmation
PreviewRenderer = Callable[[ExpenseDraft, AgentContext, ResolvedDraft], str]


@dataclass(frozen=True)
class PreparedExpense:
    draft: ExpenseDraft
    context: AgentContext
    resolved: ResolvedDraft
    preview_text: str
    digest: str

    @property
    def draft_id(self) -> str:
        return self.draft.id


def preview_digest(draft: ExpenseDraft) -> str:
    """Bind an approval to the exact figures the user was shown.

    The digest covers what money means here — amount, currency, every allocation and the
    description — so a draft that changed server-side cannot be confirmed by a stale button.
    """

    payload = {
        "id": draft.id,
        "amount_minor": draft.preview.expense.amount_minor,
        "currency": draft.preview.expense.currency,
        "description": draft.preview.expense.description,
        "allocations": sorted(
            (allocation.user_id, allocation.amount_minor)
            for allocation in draft.preview.allocations
        ),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]


class SplitFlow:
    """One instance per process; holds no state beyond the preview cache for approvals."""

    def __init__(
        self,
        client: SplitTogetherClient,
        *,
        chat: ChatModel,
        render: PreviewRenderer,
        vision: ChatModel | None = None,
        intent_timeout: float = 15.0,
        vision_timeout: float = 30.0,
        today: Callable[[], date] = date.today,
    ) -> None:
        self._client = client
        self._chat = chat
        self._render = render
        self._vision = vision
        self._intent_timeout = intent_timeout
        self._vision_timeout = vision_timeout
        self._today = today
        self._previews: dict[str, str] = {}

    # -- reads -------------------------------------------------------------- #
    async def context(self, telegram_user_id: int) -> AgentContext:
        return await self._client.get_context(telegram_user_id)

    def cached_preview(self, draft_id: str) -> str | None:
        return self._previews.get(draft_id)

    # -- prepare ------------------------------------------------------------ #
    async def prepare(
        self,
        *,
        telegram_user_id: int,
        text: str,
        image: bytes | None = None,
    ) -> PreparedExpense | Clarification:
        context = await self._client.get_context(telegram_user_id)

        receipt: ReceiptExtraction | None = None
        if image is not None:
            if self._vision is None:
                return Clarification("split.clarify.no_vision")
            try:
                receipt = await extract_receipt(
                    self._vision, image, timeout=self._vision_timeout
                )
            except AssistantError:
                # A photo we cannot read is not a dead end: the text alone may still be enough
                # (the user often writes the total), so the flow continues without the receipt.
                receipt = None

        intent = await parse_intent(
            self._chat,
            text=text,
            context=context,
            receipt=receipt,
            timeout=self._intent_timeout,
        )
        resolved = resolve_expense(
            intent,
            context=context,
            linked_user_id=context.telegram_linked_user.id,
            today=self._today(),
            receipt=receipt,
            source={"type": "telegram", "message_id": None},
        )
        if isinstance(resolved, Clarification):
            return resolved

        draft = await self._client.create_draft(telegram_user_id, payload=resolved.payload)
        preview_text = self._render(draft, context, resolved)
        self._previews[draft.id] = preview_text
        return PreparedExpense(
            draft=draft,
            context=context,
            resolved=resolved,
            preview_text=preview_text,
            digest=preview_digest(draft),
        )

    # -- commit / discard / link ------------------------------------------- #
    async def confirm(
        self, *, telegram_user_id: int, draft_id: str, digest: str
    ) -> CreatedExpense:
        """Confirm only if the draft still matches the figures the user approved."""

        current = await self._client.get_draft(telegram_user_id, draft_id)
        if preview_digest(current) != digest:
            raise StaleDraft("the draft changed since it was shown")
        expense = await self._client.confirm_draft(telegram_user_id, draft_id)
        self._previews.pop(draft_id, None)
        return expense

    async def cancel(self, *, telegram_user_id: int, draft_id: str) -> ExpenseDraft:
        draft = await self._client.cancel_draft(telegram_user_id, draft_id)
        self._previews.pop(draft_id, None)
        return draft

    async def link(self, *, telegram_user_id: int, token: str) -> dict[str, Any]:
        return await self._client.complete_link(telegram_user_id, token=token)


class StaleDraft(AssistantError):
    """The draft no longer matches the preview the approval was prepared from."""

    code = "split_draft_changed"
    message_key = "error.split_conflict"


__all__ = ["PreparedExpense", "PreviewRenderer", "SplitFlow", "StaleDraft", "preview_digest"]
