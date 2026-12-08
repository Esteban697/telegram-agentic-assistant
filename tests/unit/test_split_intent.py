"""Intent resolution: names, money and the questions asked when either is uncertain (T4).

The model's candidate is an input; the assertions are about the deterministic half — who is in
the group, where the amount came from, and what happens when a name does not resolve.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.errors import IntentUnreadable
from app.integrations.splittogether import AgentContext, AgentGroup, AgentMember, AgentUser
from app.llm.protocols import ChatResult
from app.services.receipts import ReceiptExtraction
from app.services.split_intent import (
    Clarification,
    IntentAllocation,
    IntentSplit,
    ParsedIntent,
    ResolvedDraft,
    parse_intent,
    resolve_expense,
)

TODAY = date(2026, 11, 29)


def _context(*, extra_group: bool = False) -> AgentContext:
    groups = [
        AgentGroup(
            id="g_puchitos",
            name="Puchitos",
            currency="EUR",
            members=[
                AgentMember(id="u_esteban", name="Esteban"),
                AgentMember(id="u_ana", name="Ana"),
                AgentMember(id="u_pedro", name="Pedro"),
            ],
        )
    ]
    if extra_group:
        groups.append(
            AgentGroup(
                id="g_viaje",
                name="Viaje a Portugal",
                currency="EUR",
                members=[
                    AgentMember(id="u_esteban", name="Esteban"),
                    AgentMember(id="u_ana", name="Ana"),
                ],
            )
        )
    return AgentContext(
        telegram_linked_user=AgentUser(
            id="u_esteban", display_name="Esteban", default_currency="EUR"
        ),
        groups=groups,
    )


def _receipt(**overrides) -> ReceiptExtraction:  # noqa: ANN003
    base = {
        "merchant": "Casa Pepe",
        "receipt_date": TODAY,
        "currency": "EUR",
        "total_minor": 18640,
    }
    base.update(overrides)
    return ReceiptExtraction(**base)


def _resolve(intent: ParsedIntent, *, receipt=None, context=None):  # noqa: ANN001, ANN201
    return resolve_expense(
        intent,
        context=context or _context(),
        linked_user_id="u_esteban",
        today=TODAY,
        receipt=receipt,
    )


def test_null_lists_from_the_model_mean_empty_not_malformed() -> None:
    intent = ParsedIntent.model_validate(
        {
            "description": "Cena",
            "amount_minor": 1000,
            "split": {"method": "equal", "participants": None, "exclude": None, "allocations": None},
        }
    )

    assert intent.split is not None
    assert intent.split.participants == [] and intent.split.allocations == []


def test_no_participants_means_the_whole_group_and_the_preview_says_so() -> None:
    resolved = _resolve(ParsedIntent(description="Cena", amount_minor=3000))

    assert isinstance(resolved, ResolvedDraft)
    assert resolved.payload["expense"]["split"] == {
        "method": "equal",
        "participant_user_ids": ["u_esteban", "u_ana", "u_pedro"],
    }
    # The display names who shares; the API computes the amounts.
    assert resolved.display["participants"] == ["Esteban", "Ana", "Pedro"]
    assert "amounts" not in resolved.display


def test_everyone_except_a_named_member() -> None:
    resolved = _resolve(
        ParsedIntent(
            description="Cena",
            amount_minor=3000,
            split=IntentSplit(participants=["everyone"], exclude=["Pedro"]),
        )
    )

    assert isinstance(resolved, ResolvedDraft)
    assert resolved.payload["expense"]["split"]["participant_user_ids"] == ["u_esteban", "u_ana"]


def test_the_amount_falls_back_to_the_receipt_and_the_merchant_names_the_gasto() -> None:
    resolved = _resolve(ParsedIntent(), receipt=_receipt())

    assert isinstance(resolved, ResolvedDraft)
    assert resolved.payload["expense"]["amount_minor"] == 18640
    assert resolved.payload["expense"]["description"] == "Casa Pepe"
    assert resolved.payload["receipt_extraction"]["total_minor"] == 18640


def test_an_explicit_amount_overrides_the_receipt() -> None:
    resolved = _resolve(ParsedIntent(amount_minor=2000), receipt=_receipt())

    assert isinstance(resolved, ResolvedDraft)
    assert resolved.payload["expense"]["amount_minor"] == 2000


def test_without_an_amount_anywhere_the_assistant_asks() -> None:
    clarification = _resolve(ParsedIntent(description="Cena"))

    assert isinstance(clarification, Clarification)
    assert clarification.key == "split.clarify.amount"


def test_exact_splits_must_add_up() -> None:
    ok = _resolve(
        ParsedIntent(
            description="Cena",
            amount_minor=3000,
            split=IntentSplit(
                method="exact",
                allocations=[
                    IntentAllocation(name="Esteban", amount_minor=2000),
                    IntentAllocation(name="Ana", amount_minor=1000),
                ],
            ),
        )
    )
    wrong = _resolve(
        ParsedIntent(
            description="Cena",
            amount_minor=3000,
            split=IntentSplit(
                method="exact",
                allocations=[
                    IntentAllocation(name="Esteban", amount_minor=2000),
                    IntentAllocation(name="Ana", amount_minor=500),
                ],
            ),
        )
    )

    assert isinstance(ok, ResolvedDraft)
    assert ok.payload["expense"]["split"]["allocations"] == [
        {"user_id": "u_esteban", "amount_minor": 2000},
        {"user_id": "u_ana", "amount_minor": 1000},
    ]
    assert isinstance(wrong, Clarification)
    assert wrong.key == "split.clarify.exact_mismatch"


def test_percentages_must_add_to_one_hundred() -> None:
    ok = _resolve(
        ParsedIntent(
            description="Cena",
            amount_minor=3000,
            split=IntentSplit(
                method="percentage",
                allocations=[
                    IntentAllocation(name="Esteban", basis_points=6000),
                    IntentAllocation(name="Ana", basis_points=4000),
                ],
            ),
        )
    )
    wrong = _resolve(
        ParsedIntent(
            description="Cena",
            amount_minor=3000,
            split=IntentSplit(
                method="percentage",
                allocations=[IntentAllocation(name="Esteban", basis_points=6000)],
            ),
        )
    )

    assert isinstance(ok, ResolvedDraft)
    assert ok.payload["expense"]["split"]["allocations"][0]["basis_points"] == 6000
    assert isinstance(wrong, Clarification)
    assert wrong.key == "split.clarify.percentage"


def test_an_ambiguous_group_is_a_question_with_the_options() -> None:
    clarification = _resolve(
        ParsedIntent(description="Cena", amount_minor=1000), context=_context(extra_group=True)
    )

    assert isinstance(clarification, Clarification)
    assert clarification.key == "split.clarify.group"
    assert "Puchitos" in clarification.params["options"]
    assert "Viaje a Portugal" in clarification.params["options"]


def test_a_partial_group_name_resolves_when_it_is_unique() -> None:
    resolved = _resolve(
        ParsedIntent(group="portugal", description="Cena", amount_minor=1000),
        context=_context(extra_group=True),
    )

    assert isinstance(resolved, ResolvedDraft)
    assert resolved.group_name == "Viaje a Portugal"


def test_an_unknown_participant_is_a_question_not_a_guess() -> None:
    clarification = _resolve(
        ParsedIntent(
            description="Cena",
            amount_minor=1000,
            split=IntentSplit(participants=["Marta"]),
        )
    )

    assert isinstance(clarification, Clarification)
    assert clarification.key == "split.clarify.participants"
    assert "Ana" in clarification.params["options"]


def test_the_payer_can_be_someone_else() -> None:
    resolved = _resolve(
        ParsedIntent(description="Cena", amount_minor=1000, payer="Ana")
    )

    assert isinstance(resolved, ResolvedDraft)
    assert resolved.payload["expense"]["payer_allocations"] == [
        {"user_id": "u_ana", "amount_minor": 1000}
    ]
    assert resolved.display["payer_name"] == "Ana"


def test_a_currency_mismatch_is_never_converted_silently() -> None:
    clarification = _resolve(
        ParsedIntent(description="Cena", amount_minor=1000, currency="USD")
    )

    assert isinstance(clarification, Clarification)
    assert clarification.key == "split.clarify.currency"
    assert clarification.params == {"receipt": "USD", "group": "EUR"}


def test_itemized_splitting_is_refused_with_the_alternatives() -> None:
    clarification = _resolve(
        ParsedIntent(
            description="Cena",
            amount_minor=1000,
            split=IntentSplit(method="itemized", participants=["Esteban"]),
        )
    )

    assert isinstance(clarification, Clarification)
    assert clarification.key == "split.clarify.unsupported"


def test_a_description_without_a_receipt_or_text_is_a_question() -> None:
    clarification = _resolve(ParsedIntent(amount_minor=1000))

    assert isinstance(clarification, Clarification)
    assert clarification.key == "split.clarify.description"


class FakeChat:
    model = "fake-chat"

    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[tuple[list, dict]] = []

    async def chat(self, messages, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append((messages, kwargs))
        return ChatResult(content=self.content, model=self.model)

    async def list_models(self):  # noqa: ANN201
        return [self.model]


async def test_parse_intent_returns_the_candidate_and_never_the_money() -> None:
    chat = FakeChat(
        json.dumps(
            {
                "intent": "create_expense",
                "group": "Puchitos",
                "description": "Cena",
                "split": {"method": "equal", "participants": ["everyone"], "exclude": ["Pedro"]},
            }
        )
    )

    intent = await parse_intent(chat, text="cena entre todos menos Pedro", context=_context())

    assert intent.group == "Puchitos"
    assert intent.split is not None
    assert intent.split.exclude == ["Pedro"]
    messages, kwargs = chat.calls[0]
    assert kwargs["response_format"] == "json"
    assert "Puchitos" in messages[-1].content


@pytest.mark.parametrize("reply", ["no json here", '{"split": "nonsense"}'])
async def test_an_unparseable_intent_is_a_typed_failure(reply: str) -> None:
    with pytest.raises(IntentUnreadable):
        await parse_intent(FakeChat(reply), text="cena", context=_context())
