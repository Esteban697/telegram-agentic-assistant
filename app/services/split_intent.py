"""Intent parsing and entity resolution for a shared expense (T4).

Two halves, deliberately separated:

* :func:`parse_intent` asks the model to turn a sentence into a small JSON **candidate**;
* :func:`resolve_expense` turns that candidate plus the API's own context into either a draft
  payload or a clarification.

Only the second half decides money. It never computes a share (the SplitTogether preview does),
never invents a member, and refuses to proceed when a choice would change who owes what. A model
that returns nonsense cannot spend anything: the worst outcome is one clarifying question.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from datetime import date as DateAlias
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.errors import IntentUnreadable
from app.integrations.splittogether import AgentContext, AgentGroup
from app.llm.protocols import ChatMessage, ChatModel
from app.services.receipts import ReceiptExtraction

EXPENSE_CATEGORIES = frozenset(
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
DEFAULT_CATEGORY = "other"
_SELF_TOKENS = frozenset({"me", "yo", "mi", "mí", "myself"})
_ALL_TOKENS = frozenset({"everyone", "todos", "todas", "all", "everybody", "todo el grupo"})
_PERCENT_TOTAL = 10_000

INTENT_SYSTEM_PROMPT = """\
You turn one message into a shared-expense intent. Reply with a single JSON object only.

Schema:
{
  "intent": "create_expense",
  "group": string | null,              // group name exactly as given in context
  "description": string | null,        // e.g. "Dinner at Casa Pepe"
  "amount_minor": integer | null,      // only if the user stated the amount; integer cents
  "currency": "EUR" | null,
  "date": "YYYY-MM-DD" | null,
  "category": one of food_drink, groceries, housing, transportation, travel, shopping,
              entertainment, health, utilities, other | null,
  "payer": string | null,              // "me" when the user paid; otherwise a member name
  "notes": string | null,
  "split": {
    "method": "equal" | "exact" | "percentage" | "weighted" | "itemized" | null,
    "participants": [string],          // member names, "me", or "everyone"
    "exclude": [string],               // only with "everyone"
    "allocations": [{"name": string, "amount_minor": integer,
                     "basis_points": integer, "weight": integer}]
  } | null
}

Rules:
- Use names exactly as they appear in the context. Never invent a group or a member.
- Set "group" ONLY when the user named the group. If they did not, use null even when the
  people they mention belong to one group: which group a shared expense lands in decides who
  sees it, so the assistant must ask instead of inferring it.
- "I paid", "pagué yo" -> payer "me".
- "everyone except Pedro" -> participants ["everyone"], exclude ["Pedro"].
- Do not do arithmetic: copy amounts the user said; never divide or sum.
- Leave amount_minor null if the user did not state an amount; the receipt supplies it.
- method null unless the user asked for a specific split.
"""


class IntentAllocation(BaseModel):
    name: str
    amount_minor: int | None = None
    basis_points: int | None = None
    weight: int | None = None


class IntentSplit(BaseModel):
    method: Literal["equal", "exact", "percentage", "weighted", "itemized"] | None = None
    participants: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    allocations: list[IntentAllocation] = Field(default_factory=list)

    @field_validator("participants", "exclude", "allocations", mode="before")
    @classmethod
    def _null_means_empty(cls, value: object) -> object:
        # Models routinely write ``null`` for a field they are not using; that is "none of
        # these", not a malformed intent, and refusing it turned a usable reply into an error.
        return [] if value is None else value


class ParsedIntent(BaseModel):
    intent: str = "create_expense"
    group: str | None = None
    description: str | None = None
    amount_minor: int | None = None
    currency: str | None = None
    date: DateAlias | None = None
    category: str | None = None
    payer: str | None = None
    notes: str | None = None
    split: IntentSplit | None = None


@dataclass(frozen=True)
class Clarification:
    """A question the caller renders through the catalogue; ``key`` names the entry."""

    key: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedDraft:
    group_id: str
    group_name: str
    payload: dict[str, Any]
    display: dict[str, Any]


def _normalize(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.strip().lower())
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(ascii_only.split())


def _find_member(name: str, group: AgentGroup) -> str | None:
    """Resolve one name to a member id, or ``None`` when it is not unique."""

    target = _normalize(name)
    exact = [m for m in group.members if _normalize(m.name) == target]
    if len(exact) == 1:
        return exact[0].id
    if len(exact) > 1:
        return None
    partial = [m for m in group.members if target and target in _normalize(m.name)]
    if len(partial) == 1:
        return partial[0].id
    return None


def _resolve_group(name: str | None, context: AgentContext) -> AgentGroup | Clarification:
    options = [group.name for group in context.groups]
    if not context.groups:
        return Clarification("split.clarify.no_group")
    if name is None or not name.strip():
        if len(context.groups) == 1:
            return context.groups[0]
        return Clarification("split.clarify.group", {"options": ", ".join(options)})

    target = _normalize(name)
    exact = [group for group in context.groups if _normalize(group.name) == target]
    if len(exact) == 1:
        return exact[0]
    partial = [group for group in context.groups if target in _normalize(group.name)]
    if len(partial) == 1:
        return partial[0]
    return Clarification("split.clarify.group", {"options": ", ".join(options)})


def _resolve_person(token: str | None, group: AgentGroup, linked_user_id: str) -> str | Clarification:
    if token is None or not token.strip() or _normalize(token) in _SELF_TOKENS:
        return linked_user_id
    member_id = _find_member(token, group)
    if member_id is not None:
        return member_id
    return Clarification("split.clarify.payer", {"options": _member_options(group)})


def _member_options(group: AgentGroup) -> str:
    return ", ".join(member.name for member in group.members)


def _resolve_participants(
    split: IntentSplit | None, group: AgentGroup, linked_user_id: str
) -> list[str] | Clarification:
    if split is None or (not split.participants and not split.allocations):
        # Splitwise's own default: everyone in the group shares the expense. The preview shows
        # exactly who that turned out to be, and nothing is committed without confirmation.
        return [member.id for member in group.members]

    requested = list(split.participants)
    if split.allocations:
        requested.extend(allocation.name for allocation in split.allocations)

    resolved: list[str] = []
    for token in requested:
        normalized = _normalize(token)
        if normalized in _ALL_TOKENS:
            resolved.extend(member.id for member in group.members)
            continue
        if normalized in _SELF_TOKENS:
            resolved.append(linked_user_id)
            continue
        member_id = _find_member(token, group)
        if member_id is None:
            return Clarification("split.clarify.participants", {"options": _member_options(group)})
        resolved.append(member_id)

    for excluded in split.exclude:
        normalized = _normalize(excluded)
        if normalized in _ALL_TOKENS:
            return Clarification("split.clarify.participants", {"options": _member_options(group)})
        excluded_id = _find_member(excluded, group)
        if excluded_id is None:
            return Clarification("split.clarify.participants", {"options": _member_options(group)})
        resolved = [user_id for user_id in resolved if user_id != excluded_id]

    # Preserve context order and drop duplicates, so the same set always renders the same way.
    order = {member.id: index for index, member in enumerate(group.members)}
    unique = sorted({user_id for user_id in resolved}, key=lambda user_id: order.get(user_id, 999))
    if not unique:
        return Clarification("split.clarify.participants", {"options": _member_options(group)})
    return unique


def _build_split(
    split: IntentSplit | None,
    participant_ids: list[str],
    group: AgentGroup,
    amount_minor: int,
    linked_user_id: str,
) -> dict[str, Any] | Clarification:
    method = (split.method if split else None) or "equal"
    if method == "itemized":
        return Clarification("split.clarify.unsupported")

    if method == "equal":
        return {"method": "equal", "participant_user_ids": participant_ids}

    allocations = split.allocations if split else []
    if not allocations:
        return Clarification("split.clarify.split_method")

    if method == "exact":
        rows: list[dict[str, Any]] = []
        allocated = 0
        for allocation in allocations:
            if allocation.amount_minor is None:
                return Clarification("split.clarify.split_method")
            member_id = _find_member(allocation.name, group)
            if member_id is None and _normalize(allocation.name) in _SELF_TOKENS:
                member_id = linked_user_id if linked_user_id in participant_ids else None
            if member_id is None:
                return Clarification("split.clarify.participants", {"options": _member_options(group)})
            rows.append({"user_id": member_id, "amount_minor": allocation.amount_minor})
            allocated += allocation.amount_minor
        if allocated != amount_minor:
            return Clarification(
                "split.clarify.exact_mismatch",
                {"amount": amount_minor, "allocated": allocated},
            )
        return {"method": "exact", "allocations": rows}

    if method == "percentage":
        rows = []
        total = 0
        for allocation in allocations:
            if allocation.basis_points is None:
                return Clarification("split.clarify.split_method")
            member_id = _find_member(allocation.name, group)
            if member_id is None:
                return Clarification("split.clarify.participants", {"options": _member_options(group)})
            rows.append({"user_id": member_id, "basis_points": allocation.basis_points})
            total += allocation.basis_points
        if total != _PERCENT_TOTAL:
            return Clarification("split.clarify.percentage", {"total": total})
        return {"method": "percentage", "allocations": rows}

    if method == "weighted":
        rows = []
        for allocation in allocations:
            if allocation.weight is None or allocation.weight <= 0:
                return Clarification("split.clarify.split_method")
            member_id = _find_member(allocation.name, group)
            if member_id is None:
                return Clarification("split.clarify.participants", {"options": _member_options(group)})
            rows.append({"user_id": member_id, "weight": allocation.weight})
        return {"method": "weighted", "allocations": rows}

    return Clarification("split.clarify.split_method")


def resolve_expense(
    intent: ParsedIntent,
    *,
    context: AgentContext,
    linked_user_id: str,
    today: DateAlias,
    receipt: ReceiptExtraction | None = None,
    source: dict[str, Any] | None = None,
) -> ResolvedDraft | Clarification:
    """Resolve names and money into a draft payload, or ask one focused question."""

    group = _resolve_group(intent.group, context)
    if isinstance(group, Clarification):
        return group

    amount_minor = intent.amount_minor
    if amount_minor is None and receipt is not None:
        amount_minor = receipt.total_minor
    if amount_minor is None or amount_minor <= 0:
        return Clarification("split.clarify.amount")

    currency = (intent.currency or (receipt.currency if receipt else None) or group.currency).upper()
    if currency != group.currency.upper():
        return Clarification(
            "split.clarify.currency", {"receipt": currency, "group": group.currency}
        )

    description = (intent.description or "").strip() or (
        (receipt.merchant or "").strip() if receipt else ""
    )
    if not description:
        return Clarification("split.clarify.description")

    member_ids = {member.id for member in group.members}
    if linked_user_id not in member_ids:
        return Clarification("split.clarify.no_membership", {"group": group.name})

    payer = _resolve_person(intent.payer, group, linked_user_id)
    if isinstance(payer, Clarification):
        return payer
    if payer not in member_ids:
        return Clarification("split.clarify.payer", {"options": _member_options(group)})

    participants = _resolve_participants(intent.split, group, linked_user_id)
    if isinstance(participants, Clarification):
        return participants
    if any(user_id not in member_ids for user_id in participants):
        return Clarification("split.clarify.participants", {"options": _member_options(group)})

    split_payload = _build_split(intent.split, participants, group, amount_minor, linked_user_id)
    if isinstance(split_payload, Clarification):
        return split_payload

    category = (intent.category or "").strip().lower()
    if category not in EXPENSE_CATEGORIES:
        candidate = (receipt.category_candidate or "") if receipt else ""
        category = candidate if candidate in EXPENSE_CATEGORIES else DEFAULT_CATEGORY

    expense_date = intent.date or (receipt.receipt_date if receipt else None) or today
    notes = (intent.notes or "").strip() or None

    payload: dict[str, Any] = {
        "group_id": group.id,
        "expense": {
            "description": description[:200],
            "amount_minor": amount_minor,
            "currency": currency,
            "category": category,
            "expense_date": expense_date.isoformat(),
            "payer_allocations": [{"user_id": payer, "amount_minor": amount_minor}],
            "split": split_payload,
        },
    }
    if notes:
        payload["expense"]["notes"] = notes[:2000]
    if receipt is not None:
        payload["receipt_extraction"] = {
            "merchant": receipt.merchant,
            "total_minor": receipt.total_minor,
            "confidence": receipt.confidence.model_dump(exclude_none=True),
            "warnings": receipt.warnings,
        }
    if source is not None:
        payload["source"] = source

    names = {member.id: member.name for member in group.members}
    display = {
        "group_name": group.name,
        "currency": currency,
        "amount_minor": amount_minor,
        "description": description,
        "date": expense_date.isoformat(),
        "payer_name": names.get(payer, payer),
        "participants": [names.get(user_id, user_id) for user_id in participants],
        "method": split_payload["method"],
    }
    return ResolvedDraft(
        group_id=group.id, group_name=group.name, payload=payload, display=display
    )


async def parse_intent(
    chat: ChatModel,
    *,
    text: str,
    context: AgentContext,
    receipt: ReceiptExtraction | None = None,
    timeout: float = 15.0,
) -> ParsedIntent:
    """Ask the model for an intent candidate. It cannot move money on its own."""

    context_view = {
        "groups": [
            {
                "name": group.name,
                "currency": group.currency,
                "members": [member.name for member in group.members],
                "presets": [preset.name for preset in group.presets],
            }
            for group in context.groups
        ],
        "linked_user": context.telegram_linked_user.display_name,
    }
    receipt_view = (
        {
            "merchant": receipt.merchant,
            "receipt_date": receipt.receipt_date.isoformat() if receipt.receipt_date else None,
            "currency": receipt.currency,
            "total_minor": receipt.total_minor,
            "category_candidate": receipt.category_candidate,
        }
        if receipt is not None
        else None
    )
    user_content = json.dumps(
        {"message": text, "context": context_view, "receipt": receipt_view},
        ensure_ascii=False,
    )
    result = await chat.chat(
        [
            ChatMessage(role="system", content=INTENT_SYSTEM_PROMPT),
            ChatMessage(role="user", content=user_content),
        ],
        tools=None,
        response_format="json",
        timeout=timeout,
    )
    try:
        start = result.content.find("{")
        end = result.content.rfind("}")
        payload = json.loads(result.content[start : end + 1]) if start != -1 and end > start else None
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise IntentUnreadable("the model reply contained no intent object")
    try:
        return ParsedIntent.model_validate(payload)
    except ValueError as exc:
        raise IntentUnreadable("the model reply did not match the intent schema") from exc


__all__ = [
    "Clarification",
    "IntentAllocation",
    "IntentSplit",
    "ParsedIntent",
    "ResolvedDraft",
    "parse_intent",
    "resolve_expense",
]
