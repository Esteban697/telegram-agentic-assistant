"""SplitTogether agent API client (layer 1: an external HTTP adapter).

The contract belongs to the SplitTogether repository (`docs/agent-integration.md` and its
`openapi.json`): envelope ``{data, meta}``, integer minor units, drafts that are committed by an
id-less confirm call, and idempotent confirmation replay. Every documented failure is mapped
onto a typed :class:`~app.errors.SplitTogetherError` so no caller ever parses a message string.

Never log the service token, a request body (descriptions and amounts are user data) or the raw
error envelope: method, path, status and `request_id` are enough to trace a call.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.config import Settings
from app.errors import (
    SplitTogetherAuthError,
    SplitTogetherConflict,
    SplitTogetherError,
    SplitTogetherNotFound,
    SplitTogetherNotLinked,
    SplitTogetherTimeout,
    SplitTogetherUnavailable,
    SplitTogetherValidation,
)

_CONTEXT_PATH = "/agent/context"
_DRAFTS_PATH = "/agent/expense-drafts"
_LINK_COMPLETE_PATH = "/integrations/telegram/link/complete"


# --------------------------------------------------------------------------- #
# Response models (mirrors of the SplitTogether pydantic schemas)
# --------------------------------------------------------------------------- #
class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class AgentUser(_Model):
    id: str
    display_name: str
    default_currency: str


class AgentMember(_Model):
    id: str
    name: str


class AgentPreset(_Model):
    id: str
    name: str
    split: dict[str, Any]


class AgentGroup(_Model):
    id: str
    name: str
    currency: str
    members: list[AgentMember]
    presets: list[AgentPreset] = Field(default_factory=list)


class AgentContext(_Model):
    telegram_linked_user: AgentUser
    groups: list[AgentGroup] = Field(default_factory=list)


class Allocation(_Model):
    user_id: str
    amount_minor: int


class PreviewExpense(_Model):
    description: str
    amount_minor: int
    currency: str
    category: str
    expense_date: date


class PreviewValidation(_Model):
    total_shares_minor: int
    remaining_minor: int


class ExpensePreview(_Model):
    valid: bool = True
    expense: PreviewExpense
    payer_allocations: list[Allocation] = Field(default_factory=list)
    allocations: list[Allocation] = Field(default_factory=list)
    validation: PreviewValidation
    warnings: list[str] = Field(default_factory=list)


class DuplicateCandidate(_Model):
    id: str
    description: str
    amount_minor: int
    currency: str
    expense_date: date


class ExpenseDraft(_Model):
    id: str
    group_id: str
    status: str
    expires_at: datetime
    created_at: datetime
    confirmed_expense_id: str | None = None
    preview: ExpensePreview
    duplicate_candidates: list[DuplicateCandidate] = Field(default_factory=list)
    source: dict[str, Any] | None = None


class CreatedExpense(_Model):
    id: str
    group_id: str
    description: str
    amount_minor: int
    currency: str
    expense_date: date
    allocations: list[Allocation] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
_NO_BODY = object()


@dataclass
class _CacheEntry:
    fetched_at: float
    context: AgentContext


@dataclass
class SplitTogetherClient:
    """Thin, typed wrapper over the `/api/v1` agent endpoints.

    ``client`` exists for the tests (``httpx.MockTransport``); production passes ``None`` and the
    client owns (and closes) its connection pool.
    """

    base_url: str
    token: str
    timeout: float = 10.0
    context_cache_seconds: int = 0
    client: httpx.AsyncClient | None = None
    _cache: dict[int, _CacheEntry] = field(default_factory=dict, init=False)
    _owns_client: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=self.timeout)
            self._owns_client = True

    async def aclose(self) -> None:
        if self._owns_client and self.client is not None:
            await self.client.aclose()

    # -- transport ---------------------------------------------------------- #
    def _headers(self, telegram_user_id: int) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "X-Telegram-User-Id": str(int(telegram_user_id)),
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        telegram_user_id: int,
        json_body: Any = _NO_BODY,
    ) -> dict[str, Any]:
        assert self.client is not None  # constructed in __post_init__
        url = f"{self.base_url}{path}"
        body_kwargs: dict[str, Any] = (
            {} if json_body is _NO_BODY else {"json": json_body}
        )
        try:
            response = await self.client.request(
                method,
                url,
                headers=self._headers(telegram_user_id),
                **body_kwargs,
            )
        except httpx.TimeoutException as exc:
            raise SplitTogetherTimeout("SplitTogether timed out") from exc
        except httpx.HTTPError as exc:
            raise SplitTogetherUnavailable("SplitTogether is unreachable") from exc

        payload: Any = None
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if response.status_code >= 400:
            raise _error_from(response, payload)

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise SplitTogetherUnavailable(
                "SplitTogether returned an undocumented response shape",
                status=response.status_code,
            )
        return data

    # -- endpoints ---------------------------------------------------------- #
    async def get_context(self, telegram_user_id: int) -> AgentContext:
        cache_key = int(telegram_user_id)
        if self.context_cache_seconds > 0:
            entry = self._cache.get(cache_key)
            if entry is not None and time.monotonic() - entry.fetched_at < self.context_cache_seconds:
                return entry.context

        data = await self._request("GET", _CONTEXT_PATH, telegram_user_id=cache_key)
        context = AgentContext.model_validate(data)
        if self.context_cache_seconds > 0:
            self._cache[cache_key] = _CacheEntry(time.monotonic(), context)
        return context

    def invalidate_context(self, telegram_user_id: int) -> None:
        self._cache.pop(int(telegram_user_id), None)

    async def create_draft(
        self, telegram_user_id: int, *, payload: dict[str, Any]
    ) -> ExpenseDraft:
        """Create a validated draft. **Not idempotent**: callers must not blindly retry."""

        data = await self._request(
            "POST", _DRAFTS_PATH, telegram_user_id=telegram_user_id, json_body=payload
        )
        return ExpenseDraft.model_validate(data)

    async def get_draft(self, telegram_user_id: int, draft_id: str) -> ExpenseDraft:
        data = await self._request(
            "GET", f"{_DRAFTS_PATH}/{draft_id}", telegram_user_id=telegram_user_id
        )
        return ExpenseDraft.model_validate(data)

    async def confirm_draft(self, telegram_user_id: int, draft_id: str) -> CreatedExpense:
        """Commit the stored draft. Idempotent: replay returns the original expense."""

        data = await self._request(
            "POST", f"{_DRAFTS_PATH}/{draft_id}/confirm", telegram_user_id=telegram_user_id
        )
        return CreatedExpense.model_validate(data)

    async def cancel_draft(self, telegram_user_id: int, draft_id: str) -> ExpenseDraft:
        data = await self._request(
            "POST", f"{_DRAFTS_PATH}/{draft_id}/cancel", telegram_user_id=telegram_user_id
        )
        return ExpenseDraft.model_validate(data)

    async def complete_link(self, telegram_user_id: int, *, token: str) -> dict[str, Any]:
        """Consume the one-time token produced by the web app (`link/start`)."""

        return await self._request(
            "POST",
            _LINK_COMPLETE_PATH,
            telegram_user_id=telegram_user_id,
            json_body={"token": token},
        )


def _error_from(response: httpx.Response, payload: Any) -> SplitTogetherError:
    body = payload.get("error") if isinstance(payload, dict) else None
    body = body if isinstance(body, dict) else {}
    api_code = str(body.get("code") or "") or None
    request_id = str(body.get("request_id") or "") or None
    message = str(body.get("message") or f"HTTP {response.status_code}")
    details = body.get("details") if isinstance(body.get("details"), list) else []
    common: dict[str, Any] = {
        "api_code": api_code,
        "request_id": request_id,
        "details": details,
        "status": response.status_code,
    }

    if response.status_code == 401:
        return SplitTogetherAuthError(message, **common)
    if response.status_code == 403:
        if api_code == "TELEGRAM_NOT_LINKED":
            return SplitTogetherNotLinked(message, **common)
        return SplitTogetherAuthError(message, **common)
    if response.status_code == 404:
        return SplitTogetherNotFound(message, **common)
    if response.status_code == 409:
        return SplitTogetherConflict(message, **common)
    if response.status_code == 422:
        return SplitTogetherValidation(message, **common)
    if response.status_code == 429 or response.status_code >= 500:
        return SplitTogetherUnavailable(message, **common)
    return SplitTogetherError(message, **common)


def build_splittogether_client(settings: Settings) -> SplitTogetherClient | None:
    """Construct the client when the integration is enabled; ``None`` otherwise."""

    if not settings.splittogether_enabled:
        return None
    token = settings.splittogether_agent_token.get_secret_value()
    if not token:
        return None
    return SplitTogetherClient(
        base_url=settings.splittogether_api_base_url,
        token=token,
        timeout=settings.splittogether_timeout_seconds,
        context_cache_seconds=settings.splittogether_context_cache_seconds,
    )


__all__ = [
    "AgentContext",
    "AgentGroup",
    "AgentMember",
    "AgentPreset",
    "AgentUser",
    "Allocation",
    "CreatedExpense",
    "DuplicateCandidate",
    "ExpenseDraft",
    "ExpensePreview",
    "PreviewExpense",
    "PreviewValidation",
    "SplitTogetherClient",
    "build_splittogether_client",
]
