"""SplitTogether tools: draft → approval → one commit, with no network and no model.

The fake client mirrors the real one's shapes; the assertions are about what the tools allow —
a stale digest cannot confirm, and the approval preview is the text the user was shown.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.integrations.splittogether import (
    AgentContext,
    AgentGroup,
    AgentMember,
    AgentUser,
    Allocation,
    CreatedExpense,
    DuplicateCandidate,
    ExpenseDraft,
    ExpensePreview,
    PreviewExpense,
    PreviewValidation,
)
from app.policy.risk import RiskLevel
from app.services.split_flow import SplitFlow, preview_digest
from app.tools.split import CancelArgs, ConfirmArgs, LinkArgs, PrepareArgs, SplitTools, specs

NOW = datetime(2026, 11, 29, 18, 0, tzinfo=UTC)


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


def _draft(amount_minor: int = 4320) -> ExpenseDraft:
    return ExpenseDraft(
        id="draft-0000000001",
        group_id="g_puchitos",
        status="pending",
        expires_at=NOW + timedelta(minutes=15),
        created_at=NOW,
        preview=ExpensePreview(
            expense=PreviewExpense(
                description="Cena",
                amount_minor=amount_minor,
                currency="EUR",
                category="food_drink",
                expense_date=NOW.date(),
            ),
            payer_allocations=[Allocation(user_id="u_esteban", amount_minor=amount_minor)],
            allocations=[
                Allocation(user_id="u_esteban", amount_minor=amount_minor // 2),
                Allocation(user_id="u_romina", amount_minor=amount_minor // 2),
            ],
            validation=PreviewValidation(
                total_shares_minor=amount_minor, remaining_minor=0
            ),
        ),
        duplicate_candidates=[
            DuplicateCandidate(
                id="exp_old",
                description="Cena",
                amount_minor=amount_minor,
                currency="EUR",
                expense_date=NOW.date(),
            )
        ],
    )


class FakeClient:
    def __init__(self) -> None:
        self.created_payload: dict | None = None
        self.confirmed: list[str] = []
        self.draft = _draft()
        self.changed = False

    async def get_context(self, telegram_user_id: int) -> AgentContext:
        return _context()

    async def create_draft(self, telegram_user_id: int, *, payload: dict) -> ExpenseDraft:
        self.created_payload = payload
        return self.draft

    async def get_draft(self, telegram_user_id: int, draft_id: str) -> ExpenseDraft:
        return _draft(amount_minor=9999) if self.changed else self.draft

    async def confirm_draft(self, telegram_user_id: int, draft_id: str) -> CreatedExpense:
        self.confirmed.append(draft_id)
        return CreatedExpense(
            id="exp_new",
            group_id="g_puchitos",
            description="Cena",
            amount_minor=self.draft.preview.expense.amount_minor,
            currency="EUR",
            expense_date=NOW.date(),
        )

    async def cancel_draft(self, telegram_user_id: int, draft_id: str) -> ExpenseDraft:
        return self.draft.model_copy(update={"status": "cancelled"})

    async def complete_link(self, telegram_user_id: int, *, token: str) -> dict:
        return {"user_id": "u_esteban"}


class FakeChat:
    model = "fake"

    def __init__(self, payload: dict) -> None:
        self.payload = payload

    async def chat(self, messages, **kwargs):  # noqa: ANN001, ANN003
        from app.llm.protocols import ChatResult

        return ChatResult(content=json.dumps(self.payload), model=self.model)

    async def list_models(self):  # noqa: ANN201
        return [self.model]


def _tools(*, intent: dict | None = None) -> tuple[SplitTools, FakeClient]:
    client = FakeClient()
    chat = FakeChat(
        intent
        or {
            "description": "Cena",
            "amount_minor": 4320,
            "group": "Puchitos",
            "split": {"method": "equal", "participants": ["Esteban", "rominaght"]},
        }
    )
    flow = SplitFlow(
        client,  # type: ignore[arg-type]
        chat=chat,  # type: ignore[arg-type]
        render=lambda draft, context, resolved: "PREVIEW TEXT",  # type: ignore[arg-type]
        today=lambda: NOW.date(),
    )
    tools = SplitTools(
        flow=flow,
        render_question=lambda key, params: f"Q:{key}",
        render_created=lambda expense, *, group_name: "CREATED",  # type: ignore[arg-type]
    )
    return tools, client


async def test_prepare_creates_a_draft_and_returns_preview_draft_id_and_digest() -> None:
    tools, client = _tools()

    result = await tools.prepare_split_expense(
        user_id=1, args=PrepareArgs(text="cena 43,20 entre Esteban y rominaght")
    )

    assert result.ok is True
    assert result.data["draft_id"] == "draft-0000000001"
    assert result.data["preview_text"] == "PREVIEW TEXT"
    assert result.data["digest"] == preview_digest(client.draft)
    assert client.created_payload is not None
    assert client.created_payload["group_id"] == "g_puchitos"
    assert client.created_payload["expense"]["amount_minor"] == 4320


async def test_prepare_returns_the_question_instead_of_guessing_the_amount() -> None:
    tools, client = _tools(intent={"description": "Cena", "group": "Puchitos"})

    result = await tools.prepare_split_expense(user_id=1, args=PrepareArgs(text="cena"))

    assert result.ok is True
    assert result.data["needs_clarification"] is True
    assert result.data["question"] == "Q:split.clarify.amount"
    assert client.created_payload is None


async def test_confirm_commits_once_and_reports_a_summary() -> None:
    tools, client = _tools()
    prepared = await tools.prepare_split_expense(user_id=1, args=PrepareArgs(text="cena"))

    result = await tools.confirm_split_expense(
        user_id=1,
        args=ConfirmArgs(draft_id=prepared.data["draft_id"], digest=prepared.data["digest"]),
    )

    assert result.ok is True
    assert result.data["created"] is True
    assert result.data["summary"] == "CREATED"
    assert client.confirmed == ["draft-0000000001"]


async def test_a_stale_digest_cannot_confirm_the_changed_draft() -> None:
    tools, client = _tools()
    prepared = await tools.prepare_split_expense(user_id=1, args=PrepareArgs(text="cena"))
    client.changed = True

    result = await tools.confirm_split_expense(
        user_id=1,
        args=ConfirmArgs(draft_id=prepared.data["draft_id"], digest=prepared.data["digest"]),
    )

    assert result.ok is False
    assert result.error_code == "split_draft_changed"
    assert client.confirmed == []


async def test_cancel_and_link() -> None:
    tools, _ = _tools()

    cancelled = await tools.cancel_split_expense(
        user_id=1, args=CancelArgs(draft_id="draft-0000000001")
    )
    linked = await tools.link_split_account(user_id=1, args=LinkArgs(token="x" * 20))

    assert cancelled.ok is True and cancelled.data["cancelled"] is True
    assert linked.ok is True and linked.data["linked"] is True


async def test_the_confirm_spec_carries_the_preview_text_and_requires_approval() -> None:
    tools, _ = _tools()
    registered = specs(tools)
    confirm = next(spec for spec in registered if spec.name == "confirm_split_expense")

    assert confirm.risk_level is RiskLevel.EXTERNAL
    assert confirm.requires_approval is True

    prepared = await tools.prepare_split_expense(user_id=1, args=PrepareArgs(text="cena"))
    assert confirm.preview is not None
    assert confirm.preview({"draft_id": prepared.data["draft_id"]}) == "PREVIEW TEXT"
    assert confirm.preview({"draft_id": "unknown"}) is None


def test_exactly_one_split_tool_can_move_money() -> None:
    """Only confirmation is level 2; everything else is read or reversible."""

    tools, _ = _tools()
    gated = [spec.name for spec in specs(tools) if spec.risk_level is RiskLevel.EXTERNAL]

    assert gated == ["confirm_split_expense"]
