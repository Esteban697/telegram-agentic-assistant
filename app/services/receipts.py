"""Structured receipt extraction (T3).

The vision model reads the image; the **money** is then validated here, deterministically. The
model is a candidate generator: an amount it invents, a non-integer minor unit, or a line-item
sum that cannot explain the total all become warnings or a typed failure, never a number the
assistant passes on as if it were checked.

This module renders no text and knows no Telegram: it returns a typed extraction, and the
caller turns it into Spanish through the catalogue.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from app.errors import ReceiptUnreadable
from app.llm.protocols import ChatMessage, ChatModel

# Fields whose accuracy decides whether the assistant may proceed without asking.
DEFAULT_MIN_CONFIDENCE = 0.85
_PLAUSIBLE_CATEGORIES = frozenset(
    {
        "food_drink",
        "groceries",
        "housing",
        "transportation",
        "travel",
        "shopping",
        "entertainment",
        "health",
        "utilities",
        "other",
    }
)
_TAX_TIP_TOLERANCE_MINOR = 2

RECEIPT_SYSTEM_PROMPT = """\
You extract one receipt from an image. Reply with a single JSON object and nothing else.

Schema:
{
  "merchant": string | null,
  "receipt_date": "YYYY-MM-DD" | null,
  "currency": "EUR" (ISO 4217) | null,
  "total_minor": integer | null,
  "subtotal_minor": integer | null,
  "tax_minor": integer | null,
  "tip_minor": integer | null,
  "line_items": [{"description": string, "quantity": number | null, "total_minor": integer}],
  "payment_hint": string | null,
  "category_candidate": one of food_drink, groceries, housing, transportation, travel, shopping,
                       entertainment, health, utilities, other | null,
  "confidence": {"merchant": 0-1, "date": 0-1, "total": 0-1, "currency": 0-1},
  "warnings": [string]
}

Rules:
- Amounts are INTEGER minor units: 18.64 EUR is 18640. Never send decimals or thousands
  separators, and never send a value you had to guess.
- Use null for anything not legible. Do not invent line items to make sums match.
- If the receipt is not a receipt, reply {"not_a_receipt": true}.
- confidence is your own certainty per field, 0 to 1.
"""


class ReceiptConfidence(BaseModel):
    merchant: float | None = None
    date: float | None = None
    total: float | None = None
    currency: float | None = None

    @field_validator("*")
    @classmethod
    def _clamp(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return min(max(float(value), 0.0), 1.0)


class ReceiptLineItem(BaseModel):
    description: str
    quantity: float | None = None
    total_minor: int = Field(ge=0)


class ReceiptExtraction(BaseModel):
    merchant: str | None = None
    receipt_date: date | None = None
    currency: str | None = None
    total_minor: int | None = Field(default=None, ge=0)
    subtotal_minor: int | None = Field(default=None, ge=0)
    tax_minor: int | None = Field(default=None, ge=0)
    tip_minor: int | None = Field(default=None, ge=0)
    line_items: list[ReceiptLineItem] = Field(default_factory=list)
    payment_hint: str | None = None
    category_candidate: str | None = None
    confidence: ReceiptConfidence = Field(default_factory=ReceiptConfidence)
    warnings: list[str] = Field(default_factory=list)

    @field_validator("currency")
    @classmethod
    def _upper(cls, value: str | None) -> str | None:
        return value.strip().upper() if value else None

    @field_validator("category_candidate")
    @classmethod
    def _category(cls, value: str | None) -> str | None:
        if not value:
            return None
        normalized = value.strip().lower()
        return normalized if normalized in _PLAUSIBLE_CATEGORIES else None

    @field_validator("total_minor", "subtotal_minor", "tax_minor", "tip_minor", mode="before")
    @classmethod
    def _integer_minor_units(cls, value: Any) -> Any:
        """Refuse a decimal here: 18.64 read as 18 would silently drop 64 cents."""

        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("amounts must be integer minor units")
        if isinstance(value, str) and not value.strip().lstrip("-").isdigit():
            raise ValueError("amounts must be integers")
        return value

    @model_validator(mode="after")
    def _reconcile(self) -> ReceiptExtraction:
        if self.line_items:
            items_total = sum(item.total_minor for item in self.line_items)
            expected = items_total + (self.tax_minor or 0) + (self.tip_minor or 0)
            if self.total_minor is not None and abs(self.total_minor - expected) > _TAX_TIP_TOLERANCE_MINOR:
                self.warnings.append("line_items_do_not_match_total")
            if self.subtotal_minor is not None and abs(self.subtotal_minor - items_total) > _TAX_TIP_TOLERANCE_MINOR:
                self.warnings.append("line_items_do_not_match_subtotal")
            if items_total == 0 and self.total_minor:
                self.warnings.append("line_items_empty")
        return self

    @property
    def needs_confirmation(self) -> bool:
        """True when the assistant must ask before spending the total."""

        if self.total_minor is None or not self.currency:
            return True
        return False

    def confident_enough(self, minimum: float = DEFAULT_MIN_CONFIDENCE) -> bool:
        total = self.confidence.total
        currency = self.confidence.currency
        if total is not None and total < minimum:
            return False
        if currency is not None and currency < minimum:
            return False
        return True


def _json_object(text: str) -> dict[str, Any]:
    """Extract the first JSON object from a model reply, tolerating fences and prose."""

    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ReceiptUnreadable("the model reply contained no JSON object")
    try:
        parsed = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise ReceiptUnreadable("the model reply was not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ReceiptUnreadable("the model reply was not a JSON object")
    return parsed


def parse_receipt_json(text: str) -> ReceiptExtraction:
    """Validate a model reply into an extraction. Raises ``ReceiptUnreadable``."""

    payload = _json_object(text)
    if payload.get("not_a_receipt") is True:
        raise ReceiptUnreadable("the image is not a receipt")
    try:
        return ReceiptExtraction.model_validate(payload)
    except ValueError as exc:
        # A decimal amount surfaces here as a validation failure, which is the point: the
        # alternative is passing 18 instead of 18.64 to the split API.
        raise ReceiptUnreadable("the model reply did not match the receipt schema") from exc


async def extract_receipt(
    chat: ChatModel,
    image: bytes,
    *,
    timeout: float = 30.0,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> ReceiptExtraction:
    """Read one receipt image with the configured vision model."""

    result = await chat.chat(
        [
            ChatMessage(role="system", content=RECEIPT_SYSTEM_PROMPT),
            ChatMessage(role="user", content="Extract this receipt.", images=(image,)),
        ],
        tools=None,
        response_format="json",
        timeout=timeout,
    )
    extraction = parse_receipt_json(result.content)
    if not extraction.confident_enough(min_confidence):
        extraction.warnings.append("low_confidence")
    return extraction


__all__ = [
    "DEFAULT_MIN_CONFIDENCE",
    "RECEIPT_SYSTEM_PROMPT",
    "ReceiptConfidence",
    "ReceiptExtraction",
    "ReceiptLineItem",
    "extract_receipt",
    "parse_receipt_json",
]
