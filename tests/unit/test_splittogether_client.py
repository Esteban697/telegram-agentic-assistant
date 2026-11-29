"""SplitTogether client: envelope, headers, error mapping, and the two idempotency rules.

No network: every test drives ``httpx.MockTransport``. The payloads mirror the SplitTogether
pydantic schemas so a contract change on that side shows up here as a validation failure rather
than as a wrong message to the user.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.errors import (
    SplitTogetherAuthError,
    SplitTogetherConflict,
    SplitTogetherNotFound,
    SplitTogetherNotLinked,
    SplitTogetherTimeout,
    SplitTogetherUnavailable,
    SplitTogetherValidation,
)
from app.integrations.splittogether import SplitTogetherClient, build_splittogether_client
from tests.conftest import make_settings

BASE = "https://split.test/api/v1"
TOKEN = "service-token-not-a-real-secret"

CONTEXT = {
    "data": {
        "telegram_linked_user": {"id": "usr_1", "display_name": "Alex", "default_currency": "EUR"},
        "groups": [
            {
                "id": "grp_1",
                "name": "Portugal Trip",
                "currency": "EUR",
                "members": [{"id": "usr_1", "name": "Alex"}, {"id": "usr_2", "name": "Ana"}],
                "presets": [
                    {
                        "id": "preset_1",
                        "name": "Everyone",
                        "split": {"method": "equal", "participant_user_ids": ["usr_1", "usr_2"]},
                    }
                ],
            }
        ],
    },
    "meta": {"request_id": "req_ctx"},
}

DRAFT = {
    "data": {
        "id": "5d1f6b0a-0000-4000-8000-000000000001",
        "group_id": "grp_1",
        "status": "pending",
        "expires_at": "2026-11-29T18:15:00Z",
        "created_at": "2026-11-29T18:00:00Z",
        "confirmed_expense_id": None,
        "preview": {
            "valid": True,
            "expense": {
                "description": "Dinner at Casa Pepe",
                "amount_minor": 18640,
                "currency": "EUR",
                "category": "food_drink",
                "expense_date": "2026-11-29",
            },
            "payer_allocations": [{"user_id": "usr_1", "amount_minor": 18640}],
            "allocations": [
                {"user_id": "usr_1", "amount_minor": 9320},
                {"user_id": "usr_2", "amount_minor": 9320},
            ],
            "validation": {"total_shares_minor": 18640, "remaining_minor": 0},
            "warnings": [],
        },
        "duplicate_candidates": [
            {
                "id": "exp_9",
                "description": "Dinner at Casa Pepe",
                "amount_minor": 18640,
                "currency": "EUR",
                "expense_date": "2026-11-28",
            }
        ],
        "source": {"type": "telegram"},
    },
    "meta": {"request_id": "req_draft"},
}

EXPENSE = {
    "data": {
        "id": "exp_1",
        "group_id": "grp_1",
        "description": "Dinner at Casa Pepe",
        "amount_minor": 18640,
        "currency": "EUR",
        "expense_date": "2026-11-29",
        "allocations": [{"user_id": "usr_1", "amount_minor": 9320}],
    },
    "meta": {"request_id": "req_confirm"},
}


def _client(handler, *, cache_seconds: int = 0) -> tuple[SplitTogetherClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def recorder(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    client = SplitTogetherClient(
        base_url=BASE,
        token=TOKEN,
        timeout=5.0,
        context_cache_seconds=cache_seconds,
        client=http,
    )
    return client, seen


def _json(payload: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


async def test_context_parses_the_envelope_and_sends_both_headers() -> None:
    client, seen = _client(lambda request: _json(CONTEXT))
    try:
        context = await client.get_context(5394792941)
    finally:
        await client.aclose()

    assert context.telegram_linked_user.display_name == "Alex"
    assert context.groups[0].name == "Portugal Trip"
    assert context.groups[0].presets[0].split["method"] == "equal"

    request = seen[0]
    assert request.url.path == "/api/v1/agent/context"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["X-Telegram-User-Id"] == "5394792941"


async def test_context_is_cached_and_can_be_invalidated() -> None:
    client, seen = _client(lambda request: _json(CONTEXT), cache_seconds=60)
    try:
        await client.get_context(1)
        await client.get_context(1)
        client.invalidate_context(1)
        await client.get_context(1)
    finally:
        await client.aclose()

    assert len(seen) == 2


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (401, "INVALID_AGENT_TOKEN", SplitTogetherAuthError),
        (403, "TELEGRAM_NOT_LINKED", SplitTogetherNotLinked),
        (404, "DRAFT_NOT_FOUND", SplitTogetherNotFound),
        (409, "DRAFT_EXPIRED", SplitTogetherConflict),
        (422, "VALIDATION_ERROR", SplitTogetherValidation),
        (500, "INTERNAL_ERROR", SplitTogetherUnavailable),
    ],
)
async def test_every_documented_failure_is_typed(status: int, code: str, expected: type) -> None:
    payload = {
        "error": {
            "code": code,
            "message": "something happened",
            "details": [{"field": "expense.amount_minor", "reason": "must be positive"}],
            "request_id": "req_err",
        }
    }
    client, _ = _client(lambda request: _json(payload, status=status))
    try:
        with pytest.raises(expected) as caught:
            await client.get_context(1)
    finally:
        await client.aclose()

    error = caught.value
    assert error.api_code == code
    assert error.status == status
    # The request id is the only way to trace the call in SplitTogether's logs.
    assert getattr(error, "request_id", None) == "req_err"


async def test_a_timeout_is_its_own_error_and_not_a_500() -> None:
    def raise_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("too slow")

    client, _ = _client(raise_timeout)
    try:
        with pytest.raises(SplitTogetherTimeout):
            await client.get_context(1)
    finally:
        await client.aclose()


async def test_create_draft_posts_the_payload_and_parses_preview_and_duplicates() -> None:
    sent: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        sent.update(json.loads(request.content))
        return _json(DRAFT, status=201)

    client, _ = _client(handler)
    payload = {
        "group_id": "grp_1",
        "expense": {
            "description": "Dinner at Casa Pepe",
            "amount_minor": 18640,
            "payer_allocations": [{"user_id": "usr_1", "amount_minor": 18640}],
            "split": {"method": "equal", "participant_user_ids": ["usr_1", "usr_2"]},
        },
    }
    try:
        draft = await client.create_draft(1, payload=payload)
    finally:
        await client.aclose()

    assert sent == payload
    assert draft.preview.validation.remaining_minor == 0
    assert draft.preview.allocations[0].amount_minor == 9320
    assert draft.duplicate_candidates[0].expense_date.isoformat() == "2026-11-28"
    assert draft.confirmed_expense_id is None


async def test_confirm_sends_no_body_because_the_server_commits_the_stored_draft() -> None:
    client, seen = _client(lambda request: _json(EXPENSE))
    try:
        expense = await client.confirm_draft(1, "draft-1")
    finally:
        await client.aclose()

    assert expense.id == "exp_1"
    assert seen[0].method == "POST"
    assert seen[0].url.path.endswith("/draft-1/confirm")
    # A payload here would be the assistant re-sending figures the server already validated.
    assert seen[0].content == b""


async def test_the_token_never_appears_in_an_error_message() -> None:
    payload = {"error": {"code": "INVALID_AGENT_TOKEN", "message": "Invalid credentials."}}
    client, _ = _client(lambda request: _json(payload, status=401))
    try:
        with pytest.raises(SplitTogetherAuthError) as caught:
            await client.get_context(1)
    finally:
        await client.aclose()

    assert TOKEN not in str(caught.value)
    assert TOKEN not in str(caught.value.as_log_fields())


def test_factory_returns_none_unless_enabled_and_configured() -> None:
    assert build_splittogether_client(make_settings()) is None

    # Enabled but without a token is a configuration error `problems()` reports at startup; the
    # factory must still refuse rather than build a client that would send "Bearer ".
    from app.config import Settings

    unconfigured = Settings(app_env="test", splittogether_enabled=True, splittogether_agent_token="")
    assert build_splittogether_client(unconfigured) is None

    built = build_splittogether_client(
        make_settings(splittogether_enabled=True, splittogether_agent_token=TOKEN)
    )
    assert built is not None
    assert built.base_url.endswith("/api/v1")
    asyncio.run(built.aclose())
