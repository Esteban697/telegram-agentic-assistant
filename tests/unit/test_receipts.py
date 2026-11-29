"""Receipt extraction: schema, unit safety and reconciliation (T3).

The fake chat model mirrors what the vision model returns; the assertions are about what the
assistant refuses to accept — a decimal "amount", a line-item total that cannot explain the
receipt, a reply that is not a receipt.
"""

from __future__ import annotations

import json

import pytest

from app.errors import ReceiptUnreadable
from app.llm.protocols import ChatResult
from app.services.receipts import (
    ReceiptExtraction,
    extract_receipt,
    parse_receipt_json,
)

VALID = {
    "merchant": "Casa Pepe",
    "receipt_date": "2026-11-29",
    "currency": "eur",
    "total_minor": 18640,
    "subtotal_minor": 16945,
    "tax_minor": 1695,
    "tip_minor": None,
    "line_items": [
        {"description": "Paella", "quantity": 2, "total_minor": 4200},
        {"description": "Wine", "quantity": 1, "total_minor": 3200},
    ],
    "category_candidate": "food_drink",
    "confidence": {"merchant": 0.94, "date": 0.9, "total": 0.99, "currency": 0.98},
    "warnings": [],
}


def test_a_fenced_reply_parses_and_normalises_the_currency() -> None:
    extraction = parse_receipt_json("```json\n" + json.dumps(VALID) + "\n```")

    assert extraction.merchant == "Casa Pepe"
    assert extraction.currency == "EUR"
    assert extraction.receipt_date is not None and extraction.receipt_date.isoformat() == "2026-11-29"
    assert extraction.total_minor == 18640
    assert extraction.needs_confirmation is False


def test_a_decimal_amount_is_refused_instead_of_silently_truncated() -> None:
    payload = dict(VALID, total_minor=186.40)

    with pytest.raises(ReceiptUnreadable):
        parse_receipt_json(json.dumps(payload))


def test_line_items_that_cannot_explain_the_total_become_a_warning() -> None:
    payload = dict(VALID, total_minor=99000, subtotal_minor=None, tax_minor=None)

    extraction = parse_receipt_json(json.dumps(payload))

    assert "line_items_do_not_match_total" in extraction.warnings
    # The total is still reported: the assistant asks, it does not overwrite the receipt.
    assert extraction.total_minor == 99000


def test_an_image_that_is_not_a_receipt_is_unreadable() -> None:
    with pytest.raises(ReceiptUnreadable):
        parse_receipt_json('{"not_a_receipt": true}')


def test_a_reply_without_json_is_unreadable() -> None:
    with pytest.raises(ReceiptUnreadable):
        parse_receipt_json("Lo siento, no puedo ver la imagen.")


def test_a_missing_total_requires_confirmation() -> None:
    payload = dict(VALID, total_minor=None)

    extraction = parse_receipt_json(json.dumps(payload))

    assert extraction.needs_confirmation is True


def test_confidence_below_the_threshold_is_reported_but_the_extraction_survives() -> None:
    payload = dict(VALID, confidence={"total": 0.4, "currency": 0.99})
    extraction = ReceiptExtraction.model_validate(payload)

    assert extraction.confident_enough(0.85) is False
    assert extraction.total_minor == 18640


class FakeChat:
    model = "fake-vision"

    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[tuple[list, dict]] = []

    async def chat(self, messages, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append((messages, kwargs))
        return ChatResult(content=self.content, model=self.model)

    async def list_models(self):  # noqa: ANN201
        return [self.model]


async def test_extract_receipt_sends_the_image_and_marks_low_confidence() -> None:
    payload = dict(VALID, confidence={"total": 0.5, "currency": 0.9})
    chat = FakeChat(json.dumps(payload))

    extraction = await extract_receipt(chat, b"\x89PNG-fake", timeout=5.0)

    assert extraction.total_minor == 18640
    assert "low_confidence" in extraction.warnings
    messages, kwargs = chat.calls[0]
    assert messages[-1].images == (b"\x89PNG-fake",)
    assert kwargs["response_format"] == "json"
    assert kwargs["tools"] is None
