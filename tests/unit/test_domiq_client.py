"""DOMIQ client: signing, envelope handling, error mapping and idempotency headers.

No network: every test drives ``httpx.MockTransport``. The signing vector is the one published
in DOMIQ's ``integrations/telegram-assistant-integration.md`` §5.3, so a drift in the canonical
string shows up here before it becomes a ``401`` in production.
"""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.errors import (
    DomIQAmbiguous,
    DomIQAuth,
    DomIQConflict,
    DomIQNotFound,
    DomIQTimeout,
    DomIQUnavailable,
    DomIQUnmappedSender,
    DomIQValidation,
)
from app.integrations.domiq import (
    EXECUTE_PATH,
    PREVIEW_PATH,
    DomIQClient,
    build_domiq_client,
)
from tests.conftest import make_settings

BASE = "https://domiq.test"
SECRET = "test-shared-secret-not-a-real-one"

PREVIEW_PATH_DOC = "/api/v1/assistant/grocery/commands/preview"

PREVIEW_DATA = {
    "data": {
        "intent": {
            "type": "add",
            "items": [{"name": "Coffee", "quantity": "1", "unit": "item", "note": None}],
        },
        "summary": "Add Coffee ×1.",
        "needs_clarification": False,
        "candidates": [],
        "message": None,
    },
    "meta": {"request_id": "req_preview"},
}

EXECUTE_DATA = {
    "data": {
        "action": "add",
        "message": "Added to the shared list: Coffee ×1.",
        "items": [{"id": "itm_1", "display_name": "Coffee", "quantity": 1.0, "unit": "item"}],
        "counts": {"active": 1, "purchased": 0},
        "intent": {"type": "add"},
    },
    "meta": {"request_id": "req_execute"},
}


def _client(handler, *, timeout: float = 5.0) -> tuple[DomIQClient, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return DomIQClient(base_url=BASE, shared_secret=SECRET, timeout=timeout, client=http), http


def _envelope(response_json, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=response_json)


def _error(status: int, code: str, message: str = "nope", details=None) -> httpx.Response:
    return httpx.Response(
        status,
        json={
            "error": {
                "code": code,
                "message": message,
                "details": details,
                "request_id": "req_err",
            }
        },
    )


# --------------------------------------------------------------------------- #
# Signing
# --------------------------------------------------------------------------- #
def test_signing_matches_domiq_published_test_vector() -> None:
    """The exact vector from the DOMIQ guide §5.3."""

    signature = DomIQClient.sign(
        secret="test-shared-secret",
        timestamp="1766260000",
        nonce="0123456789abcdef0123456789abcdef",
        method="POST",
        path=PREVIEW_PATH_DOC,
        body=b'{"telegram_user_id":"123456789","text":"add coffee"}',
    )
    assert signature == "3806402aa82c0c0278e45d640c933e5a44c5be6af7e4caf64da63d907368dbe7"


def test_serialize_is_compact_and_sorted() -> None:
    assert DomIQClient.serialize({"b": 1, "a": 2}) == b'{"a":2,"b":1}'


async def test_signature_covers_the_exact_bytes_sent() -> None:
    """Re-serializing after signing is the classic way to get ``401 INVALID_SIGNATURE``."""

    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "body": request.content,
                "path": request.url.path,
                "method": request.method,
                "timestamp": request.headers["X-DOMIQ-Timestamp"],
                "nonce": request.headers["X-DOMIQ-Nonce"],
                "signature": request.headers["X-DOMIQ-Signature"],
            }
        )
        return _envelope(PREVIEW_DATA)

    client, http = _client(handler)
    try:
        await client.preview(123456789, "add coffee")
    finally:
        await http.aclose()

    call = seen[0]
    expected = DomIQClient.sign(
        secret=SECRET,
        timestamp=str(call["timestamp"]),
        nonce=str(call["nonce"]),
        method=str(call["method"]),
        path=str(call["path"]),
        body=call["body"],  # type: ignore[arg-type]
    )
    assert call["signature"] == expected
    assert call["path"] == PREVIEW_PATH
    assert json.loads(call["body"]) == {"telegram_user_id": "123456789", "text": "add coffee"}


async def test_every_request_uses_a_fresh_nonce() -> None:
    nonces: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonces.append(request.headers["X-DOMIQ-Nonce"])
        return _envelope(PREVIEW_DATA)

    client, http = _client(handler)
    try:
        await client.preview(1, "add coffee")
        await client.preview(1, "add coffee")
    finally:
        await http.aclose()

    assert len(set(nonces)) == 2
    assert all(8 <= len(nonce) <= 128 for nonce in nonces)


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
async def test_preview_returns_the_documented_shape() -> None:
    client, http = _client(lambda request: _envelope(PREVIEW_DATA))
    try:
        data = await client.preview(123456789, "add coffee")
    finally:
        await http.aclose()

    assert data["intent"]["type"] == "add"
    assert data["needs_clarification"] is False


async def test_execute_sends_the_idempotency_key() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["key"] = request.headers.get("Idempotency-Key")
        captured["body"] = json.loads(request.content)
        return _envelope(EXECUTE_DATA)

    client, http = _client(handler)
    intent = {"type": "add", "items": [{"name": "Coffee", "quantity": 1, "unit": "item"}]}
    try:
        await client.execute(123456789, intent, idempotency_key="tg:98765")
    finally:
        await http.aclose()

    assert captured["key"] == "tg:98765"
    assert captured["body"] == {"telegram_user_id": "123456789", "intent": intent}


async def test_preview_without_an_intent_is_undocumented() -> None:
    client, http = _client(lambda request: _envelope({"data": {"summary": "?"}}))
    try:
        with pytest.raises(DomIQUnavailable):
            await client.preview(1, "add coffee")
    finally:
        await http.aclose()


# --------------------------------------------------------------------------- #
# Error mapping
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (_error(401, "INVALID_SIGNATURE"), DomIQAuth),
        (_error(403, "TELEGRAM_SENDER_UNMAPPED"), DomIQUnmappedSender),
        (_error(403, "FORBIDDEN"), DomIQAuth),
        (_error(404, "ITEM_NOT_FOUND"), DomIQNotFound),
        (_error(409, "AMBIGUOUS_ITEM", details=[{"id": "itm_1"}]), DomIQAmbiguous),
        (_error(409, "IDEMPOTENCY_IN_PROGRESS"), DomIQConflict),
        (_error(409, "IDEMPOTENCY_MISMATCH"), DomIQConflict),
        (_error(422, "VALIDATION_ERROR"), DomIQValidation),
        (_error(503, "SERVICE_AUTH_NOT_CONFIGURED"), DomIQUnavailable),
    ],
)
async def test_documented_failures_map_to_typed_errors(response, expected) -> None:
    client, http = _client(lambda request: response)
    try:
        with pytest.raises(expected) as caught:
            await client.preview(1, "add coffee")
    finally:
        await http.aclose()

    assert caught.value.request_id == "req_err"
    assert caught.value.status == response.status_code


async def test_ambiguous_carries_the_candidates() -> None:
    client, http = _client(
        lambda request: _error(409, "AMBIGUOUS_ITEM", details=[{"id": "itm_1"}, {"id": "itm_2"}])
    )
    try:
        with pytest.raises(DomIQAmbiguous) as caught:
            await client.preview(1, "remove coffee")
    finally:
        await http.aclose()

    assert [item["id"] for item in caught.value.details] == ["itm_1", "itm_2"]


async def test_a_timeout_is_typed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client, http = _client(handler)
    try:
        with pytest.raises(DomIQTimeout):
            await client.preview(1, "add coffee")
    finally:
        await http.aclose()


async def test_a_transport_failure_is_typed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client, http = _client(handler)
    try:
        with pytest.raises(DomIQUnavailable):
            await client.preview(1, "add coffee")
    finally:
        await http.aclose()


async def test_a_non_json_response_is_undocumented() -> None:
    client, http = _client(lambda request: httpx.Response(200, text="not json"))
    try:
        with pytest.raises(DomIQUnavailable):
            await client.preview(1, "add coffee")
    finally:
        await http.aclose()


# --------------------------------------------------------------------------- #
# Wiring
# --------------------------------------------------------------------------- #
def test_builder_returns_none_when_disabled() -> None:
    assert build_domiq_client(make_settings(domiq_enabled=False)) is None


def test_builder_returns_none_without_a_secret() -> None:
    valid = make_settings(
        domiq_enabled=True,
        domiq_api_base_url="https://domiq.test",
        domiq_shared_secret=SECRET,
    )
    settings = valid.model_copy(update={"domiq_shared_secret": SecretStr("")})
    assert build_domiq_client(settings) is None


def test_builder_builds_when_enabled() -> None:
    settings = make_settings(
        domiq_enabled=True,
        domiq_api_base_url="https://domiq.test",
        domiq_shared_secret=SECRET,
    )
    built = build_domiq_client(settings)
    assert isinstance(built, DomIQClient)
    assert built.base_url == "https://domiq.test"


def test_enabling_without_a_secret_is_a_startup_problem() -> None:
    valid = make_settings(
        domiq_enabled=True,
        domiq_api_base_url="https://domiq.test",
        domiq_shared_secret=SECRET,
    )
    settings = valid.model_copy(update={"domiq_shared_secret": SecretStr("")})
    problems = settings.problems()
    assert any("DOMIQ_SHARED_SECRET" in problem for problem in problems)


def test_plain_http_is_refused_outside_development() -> None:
    valid = make_settings(
        domiq_enabled=True,
        domiq_api_base_url="https://domiq.test",
        domiq_shared_secret=SECRET,
    )
    settings = valid.model_copy(update={"domiq_api_base_url": "http://127.0.0.1:8000"})
    problems = settings.problems()
    assert any("https://" in problem and "DOMIQ_API_BASE_URL" in problem for problem in problems)


def test_plain_http_is_allowed_in_development() -> None:
    settings = make_settings(
        app_env="development",
        domiq_enabled=True,
        domiq_api_base_url="http://127.0.0.1:8000",
        domiq_shared_secret=SECRET,
    )
    assert not any("DOMIQ" in problem for problem in settings.problems())


def test_settings_defaults_keep_the_integration_off() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.domiq_enabled is False


def test_the_secret_is_never_rendered() -> None:
    settings = make_settings(
        domiq_enabled=True,
        domiq_api_base_url="https://domiq.test",
        domiq_shared_secret=SECRET,
    )
    assert SECRET not in repr(settings)
