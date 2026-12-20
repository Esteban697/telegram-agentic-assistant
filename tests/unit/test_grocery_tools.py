"""DOMIQ grocery tools: passthrough, local intent guards, idempotency key and risk levels.

The client is a double: these tests are about what the tool layer guarantees before and after a
call, not about HTTP (``test_domiq_client.py`` covers the wire).
"""

from __future__ import annotations

import re
from typing import Any

from app.errors import DomIQAmbiguous, DomIQUnmappedSender
from app.logging_config import clear_request_context, set_request_context
from app.policy.risk import RiskLevel
from app.tools.grocery import ExecuteArgs, GroceryTools, PreviewArgs, specs

PREVIEW = {
    "intent": {
        "type": "add",
        "items": [{"name": "Oat milk", "quantity": "2", "unit": "item", "note": None}],
    },
    "summary": "Add Oat milk ×2.",
    "needs_clarification": False,
    "candidates": [],
    "message": None,
}

EXECUTE = {
    "action": "add",
    "message": "Added to the shared list: Oat milk ×2.",
    "items": [{"id": "itm_1", "display_name": "Oat milk", "quantity": 2.0, "unit": "item"}],
    "counts": {"active": 1, "purchased": 0},
}


class FakeClient:
    def __init__(self, *, preview: dict[str, Any] | None = None, execute: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.preview_data = preview if preview is not None else PREVIEW
        self.execute_data = execute if execute is not None else EXECUTE
        self.error = error
        self.calls: list[tuple[Any, ...]] = []

    async def preview(self, telegram_user_id: int, text: str) -> dict[str, Any]:
        self.calls.append(("preview", telegram_user_id, text))
        if self.error is not None:
            raise self.error
        return self.preview_data

    async def execute(
        self, telegram_user_id: int, intent: dict[str, Any], *, idempotency_key: str
    ) -> dict[str, Any]:
        self.calls.append(("execute", telegram_user_id, intent, idempotency_key))
        if self.error is not None:
            raise self.error
        return self.execute_data


# --------------------------------------------------------------------------- #
# Preview
# --------------------------------------------------------------------------- #
async def test_preview_passes_the_sentence_and_the_numeric_id() -> None:
    client = FakeClient()
    tools = GroceryTools(client=client)  # type: ignore[arg-type]

    result = await tools.preview_grocery_command(
        user_id=5394792941, args=PreviewArgs(text="add two oat milks")
    )

    assert result.ok is True
    assert client.calls == [("preview", 5394792941, "add two oat milks")]
    assert result.data["intent"] == PREVIEW["intent"]
    assert result.data["needs_clarification"] is False


async def test_preview_surfaces_candidates_without_executing() -> None:
    client = FakeClient(
        preview={
            "intent": {"type": "remove", "name": "Coffee", "item_id": None},
            "summary": "Remove Coffee.",
            "needs_clarification": True,
            "candidates": [{"id": "itm_1", "display_name": "Coffee", "unit": "pack"}],
            "message": "Which coffee?",
        }
    )
    tools = GroceryTools(client=client)  # type: ignore[arg-type]

    result = await tools.preview_grocery_command(
        user_id=1, args=PreviewArgs(text="remove coffee")
    )

    assert result.ok is True
    assert result.data["needs_clarification"] is True
    assert result.data["candidates"] == [{"id": "itm_1", "display_name": "Coffee", "unit": "pack"}]
    assert [call[0] for call in client.calls] == ["preview"]


# --------------------------------------------------------------------------- #
# Execute
# --------------------------------------------------------------------------- #
async def test_execute_sends_the_intent_unchanged_with_the_update_id_as_key() -> None:
    client = FakeClient()
    tools = GroceryTools(client=client)  # type: ignore[arg-type]
    intent = PREVIEW["intent"]

    set_request_context(update_id=98765)
    try:
        result = await tools.execute_grocery_intent(
            user_id=5394792941, args=ExecuteArgs(intent=intent)
        )
    finally:
        clear_request_context()

    assert result.ok is True
    kind, user_id, sent, key = client.calls[0]
    assert (kind, user_id) == ("execute", 5394792941)
    assert sent == intent
    assert key == "tg:98765"


async def test_execute_without_an_update_id_uses_a_fresh_key() -> None:
    client = FakeClient()
    tools = GroceryTools(client=client)  # type: ignore[arg-type]

    clear_request_context()
    await tools.execute_grocery_intent(user_id=1, args=ExecuteArgs(intent=PREVIEW["intent"]))
    await tools.execute_grocery_intent(user_id=1, args=ExecuteArgs(intent=PREVIEW["intent"]))

    keys = [call[3] for call in client.calls]
    assert all(re.fullmatch(r"tg:[0-9a-f]{32}", key) for key in keys)
    assert keys[0] != keys[1]


async def test_a_malformed_intent_never_reaches_the_api() -> None:
    client = FakeClient()
    tools = GroceryTools(client=client)  # type: ignore[arg-type]

    for intent in (
        {},
        {"type": "delete_everything"},
        {"type": "add", "items": []},
        {"type": "add", "items": [{"quantity": 1}]},
        {"type": "remove"},
        {"type": "mark_purchased", "name": "  "},
    ):
        result = await tools.execute_grocery_intent(
            user_id=1, args=ExecuteArgs(intent=intent)
        )
        assert result.ok is False
        assert result.error_code == "invalid_grocery_intent"

    assert client.calls == []


async def test_a_list_intent_is_allowed_without_other_fields() -> None:
    client = FakeClient(execute={"action": "list", "message": "…", "items": [], "counts": {}})
    tools = GroceryTools(client=client)  # type: ignore[arg-type]

    result = await tools.execute_grocery_intent(
        user_id=1, args=ExecuteArgs(intent={"type": "list"})
    )

    assert result.ok is True
    assert client.calls[0][0] == "execute"


# --------------------------------------------------------------------------- #
# Failures
# --------------------------------------------------------------------------- #
async def test_an_unlinked_sender_is_a_typed_failure_with_its_message_key() -> None:
    error = DomIQUnmappedSender("unmapped", api_code="TELEGRAM_SENDER_UNMAPPED")
    client = FakeClient(error=error)
    tools = GroceryTools(client=client)  # type: ignore[arg-type]

    result = await tools.preview_grocery_command(user_id=1, args=PreviewArgs(text="add coffee"))

    assert result.ok is False
    assert result.error_code == "domiq_unmapped"
    assert result.message_key == "error.domiq_unmapped"


async def test_ambiguity_carries_the_candidates_into_the_detail() -> None:
    error = DomIQAmbiguous("ambiguous", details=[{"id": "itm_1"}, {"id": "itm_2"}])
    client = FakeClient(error=error)
    tools = GroceryTools(client=client)  # type: ignore[arg-type]

    result = await tools.execute_grocery_intent(
        user_id=1, args=ExecuteArgs(intent={"type": "remove", "name": "Coffee"})
    )

    assert result.ok is False
    assert result.error_code == "domiq_ambiguous"
    assert "itm_1" in result.detail


# --------------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------------- #
def test_specs_declare_the_agreed_risk_levels_and_no_approval_tap() -> None:
    client = FakeClient()
    declared = {spec.name: spec for spec in specs(GroceryTools(client=client))}  # type: ignore[arg-type]

    assert set(declared) == {"preview_grocery_command", "execute_grocery_intent"}
    assert declared["preview_grocery_command"].risk_level is RiskLevel.READ
    assert declared["execute_grocery_intent"].risk_level is RiskLevel.REVERSIBLE
    assert all(not spec.requires_approval for spec in declared.values())


def test_the_execute_description_warns_against_editing_the_intent() -> None:
    client = FakeClient()
    declared = {spec.name: spec for spec in specs(GroceryTools(client=client))}  # type: ignore[arg-type]

    assert "unchanged" in declared["execute_grocery_intent"].description
    assert "Spanish" in declared["execute_grocery_intent"].description
