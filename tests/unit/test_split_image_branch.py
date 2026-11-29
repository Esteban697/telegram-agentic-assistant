"""The image branch: a photo with an expense instruction prepares a draft and asks for approval.

Driven at the handler method with a fake flow, so the assertions are about routing and the
approval wiring: the preview is sent, the pending action names the confirmation tool, and a
plain question still goes to vision.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.bot.handlers import TelegramHandlers
from app.integrations.splittogether import (
    AgentContext,
    AgentGroup,
    AgentMember,
    AgentUser,
    Allocation,
    ExpenseDraft,
    ExpensePreview,
    PreviewExpense,
    PreviewValidation,
)
from app.policy.authz import TelegramIdentity
from app.services.split_flow import PreparedExpense
from app.services.split_intent import Clarification, ResolvedDraft
from tests.conftest import RecordingTelegram, make_settings

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
NOW = datetime(2026, 11, 29, 18, 0, tzinfo=UTC)


class FakeTelegram(RecordingTelegram):
    async def get_file(self, **kwargs: Any):  # noqa: ANN201
        from app.bot.telegram_client import DownloadedFile

        return DownloadedFile(file_id="f", file_path="p", file_size=len(PNG), content=PNG)


class FakeConversations:
    def __init__(self) -> None:
        self.recorded: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> None:
        self.recorded.append(kwargs)


class FakeApprovals:
    def __init__(self) -> None:
        self.prepared: list[dict[str, Any]] = []
        self.attached: list[dict[str, Any]] = []

    async def prepare(self, **kwargs: Any):  # noqa: ANN201
        self.prepared.append(kwargs)

        class Request:
            action_id = "act-1"
            args_hash = "a" * 64
            args_revision = 1

        return Request()

    async def attach_message(self, **kwargs: Any) -> None:
        self.attached.append(kwargs)


class FakeFlow:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def prepare(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.result


def _context() -> AgentContext:
    return AgentContext(
        telegram_linked_user=AgentUser(
            id="u_esteban", display_name="Esteban", default_currency="EUR"
        ),
        groups=[
            AgentGroup(
                id="g_puchitos",
                name="Puchitos",
                currency="EUR",
                members=[
                    AgentMember(id="u_esteban", name="Esteban"),
                    AgentMember(id="u_romina", name="rominaght"),
                ],
            )
        ],
    )


def _prepared() -> PreparedExpense:
    draft = ExpenseDraft(
        id="draft-1",
        group_id="g_puchitos",
        status="pending",
        expires_at=NOW + timedelta(minutes=15),
        created_at=NOW,
        preview=ExpensePreview(
            expense=PreviewExpense(
                description="Cena",
                amount_minor=4320,
                currency="EUR",
                category="food_drink",
                expense_date=date(2026, 11, 29),
            ),
            payer_allocations=[Allocation(user_id="u_esteban", amount_minor=4320)],
            allocations=[
                Allocation(user_id="u_esteban", amount_minor=2160),
                Allocation(user_id="u_romina", amount_minor=2160),
            ],
            validation=PreviewValidation(total_shares_minor=4320, remaining_minor=0),
        ),
    )
    resolved = ResolvedDraft(
        group_id="g_puchitos", group_name="Puchitos", payload={"expense": {}}, display={}
    )
    return PreparedExpense(
        draft=draft,
        context=_context(),
        resolved=resolved,
        preview_text="PREVIEW TEXT",
        digest="d" * 32,
    )


def _handlers(flow: FakeFlow) -> tuple[TelegramHandlers, RecordingTelegram, FakeApprovals]:
    telegram = FakeTelegram()
    approvals = FakeApprovals()
    handlers = TelegramHandlers(
        settings=make_settings(),
        telegram=telegram,  # type: ignore[arg-type]
        agent=None,  # type: ignore[arg-type]
        conversations=FakeConversations(),  # type: ignore[arg-type]
        approvals=approvals,  # type: ignore[arg-type]
        split_flow=flow,  # type: ignore[arg-type]
    )
    return handlers, telegram, approvals


async def test_a_photo_with_an_expense_caption_prepares_a_draft_and_asks_for_approval() -> None:
    flow = FakeFlow(_prepared())
    handlers, telegram, approvals = _handlers(flow)
    identity = TelegramIdentity(user_id=42, chat_id=4242)

    outcome = await handlers._handle_image(  # noqa: SLF001 - the branch under test
        identity, item={"file_id": "f"}, caption="apunta este gasto y divídelo", update_id=7
    )

    assert outcome.detail == "split_approval_requested"
    texts = [call.kwargs["text"] for call in telegram.calls if call.method == "sendMessage"]
    assert texts[0] == "PREVIEW TEXT"

    assert len(approvals.prepared) == 1
    prepared = approvals.prepared[0]
    assert prepared["action_type"] == "confirm_split_expense"
    assert prepared["args"] == {"draft_id": "draft-1", "digest": "d" * 32}
    assert prepared["preview_text"] == "PREVIEW TEXT"

    buttoned = [call for call in telegram.calls if call.kwargs.get("reply_markup")]
    assert buttoned and buttoned[-1].kwargs["reply_markup"]["inline_keyboard"]
    assert flow.calls[0]["image"] == PNG


async def test_a_clarification_is_replied_instead_of_a_preview() -> None:
    flow = FakeFlow(Clarification("split.clarify.amount"))
    handlers, telegram, approvals = _handlers(flow)

    outcome = await handlers._handle_image(  # noqa: SLF001
        TelegramIdentity(user_id=42, chat_id=4242),
        item={"file_id": "f"},
        caption="apunta este gasto",
        update_id=8,
    )

    assert outcome.detail == "split_clarification"
    texts = [call.kwargs["text"] for call in telegram.calls if call.method == "sendMessage"]
    assert "¿De cuánto es el gasto?" in texts[0]
    assert approvals.prepared == []


async def test_a_question_about_a_photo_does_not_reach_the_expense_flow() -> None:
    flow = FakeFlow(_prepared())
    handlers, telegram, _ = _handlers(flow)

    outcome = await handlers._handle_image(  # noqa: SLF001
        TelegramIdentity(user_id=42, chat_id=4242),
        item={"file_id": "f"},
        caption="¿qué pone aquí?",
        update_id=9,
    )

    assert flow.calls == []
    assert outcome.detail == "vision_disabled"
