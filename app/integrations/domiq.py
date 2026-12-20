"""DOMIQ grocery API client (layer 1: an external HTTP adapter).

The contract belongs to the DOMIQ repository (`integrations/TELEGRAM.md` and its
`openapi.json`): HMAC-signed requests under ``/api/v1/assistant/*``, a ``{data, meta}`` envelope,
and command execution that is idempotent per ``Idempotency-Key``. Every documented failure is
mapped onto a typed :class:`~app.errors.DomIQError` so no caller parses a message string.

The signature covers the exact bytes sent, so the body is serialized once with sorted keys and
sent as ``content=``: re-serializing (``json=``) could reorder or re-space it and every request
would fail with ``401 INVALID_SIGNATURE``.

Never log the shared secret, a request body (grocery text and items are user data) or the raw
error envelope: method, path, status and ``request_id`` are enough to trace a call.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import Settings
from app.errors import (
    DomIQAmbiguous,
    DomIQAuth,
    DomIQConflict,
    DomIQError,
    DomIQNotFound,
    DomIQTimeout,
    DomIQUnavailable,
    DomIQUnmappedSender,
    DomIQValidation,
)

_logger = logging.getLogger(__name__)

PREVIEW_PATH = "/api/v1/assistant/grocery/commands/preview"
EXECUTE_PATH = "/api/v1/assistant/grocery/commands/execute"


@dataclass
class DomIQClient:
    """Thin, typed wrapper over the signed assistant endpoints.

    ``client`` exists for the tests (``httpx.MockTransport``); production passes ``None`` and the
    client owns (and closes) its connection pool.
    """

    base_url: str
    shared_secret: str
    timeout: float = 15.0
    client: httpx.AsyncClient | None = None
    _owns_client: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=self.timeout)
            self._owns_client = True

    async def aclose(self) -> None:
        if self._owns_client and self.client is not None:
            await self.client.aclose()

    # -- signing ------------------------------------------------------------ #
    @staticmethod
    def sign(
        *,
        secret: str,
        timestamp: str,
        nonce: str,
        method: str,
        path: str,
        body: bytes,
    ) -> str:
        """HMAC-SHA256 over ``timestamp.nonce.METHOD.path.sha256(body)``, lowercase hex."""

        digest = hashlib.sha256(body).hexdigest()
        canonical = f"{timestamp}.{nonce}.{method.upper()}.{path}.{digest}"
        return hmac.new(
            secret.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def serialize(payload: dict[str, Any]) -> bytes:
        """Serialize once; the signature and the request body must be these exact bytes."""

        return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")

    def _headers(
        self,
        method: str,
        path: str,
        body: bytes,
        idempotency_key: str | None,
    ) -> dict[str, str]:
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-DOMIQ-Timestamp": timestamp,
            "X-DOMIQ-Nonce": nonce,
            "X-DOMIQ-Signature": self.sign(
                secret=self.shared_secret,
                timestamp=timestamp,
                nonce=nonce,
                method=method,
                path=path,
                body=body,
            ),
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    # -- transport ---------------------------------------------------------- #
    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        assert self.client is not None  # constructed in __post_init__
        body = self.serialize(payload)
        headers = self._headers("POST", path, body, idempotency_key)

        try:
            response = await self.client.post(
                f"{self.base_url}{path}",
                content=body,
                headers=headers,
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise DomIQTimeout("DOMIQ timed out") from exc
        except httpx.HTTPError as exc:
            raise DomIQUnavailable("DOMIQ is unreachable") from exc

        envelope: Any = None
        try:
            envelope = response.json()
        except ValueError:
            envelope = None

        if response.status_code >= 400:
            raise _error_from(response, envelope)

        data = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(data, dict):
            raise DomIQUnavailable(
                "DOMIQ returned an undocumented response shape",
                status=response.status_code,
            )
        meta = envelope.get("meta") if isinstance(envelope, dict) else None
        request_id = meta.get("request_id") if isinstance(meta, dict) else None
        _logger.debug(
            "domiq call",
            extra={
                "method": "POST",
                "path": path,
                "status": response.status_code,
                "request_id": request_id,
            },
        )
        return data

    # -- endpoints ---------------------------------------------------------- #
    async def preview(self, telegram_user_id: int, text: str) -> dict[str, Any]:
        """Parse a grocery sentence without writing anything. Safe to retry (new nonce each call)."""

        data = await self._post(
            PREVIEW_PATH,
            {"telegram_user_id": str(int(telegram_user_id)), "text": text},
        )
        if not isinstance(data.get("intent"), dict):
            raise DomIQUnavailable("DOMIQ preview returned no intent")
        return data

    async def execute(
        self,
        telegram_user_id: int,
        intent: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Apply a previewed intent. Idempotent: replaying the same key returns the stored result."""

        data = await self._post(
            EXECUTE_PATH,
            {"telegram_user_id": str(int(telegram_user_id)), "intent": intent},
            idempotency_key=idempotency_key,
        )
        if not isinstance(data.get("action"), str):
            raise DomIQUnavailable("DOMIQ execute returned no action")
        return data


def _error_from(response: httpx.Response, envelope: Any) -> DomIQError:
    body = envelope.get("error") if isinstance(envelope, dict) else None
    body = body if isinstance(body, dict) else {}
    api_code = str(body.get("code") or "") or None
    request_id = str(body.get("request_id") or "") or None
    message = str(body.get("message") or f"HTTP {response.status_code}")
    raw_details = body.get("details")
    details = raw_details if isinstance(raw_details, list) else []
    common: dict[str, Any] = {
        "api_code": api_code,
        "request_id": request_id,
        "details": details,
        "status": response.status_code,
    }

    if response.status_code == 401:
        return DomIQAuth(message, **common)
    if response.status_code == 403:
        if api_code == "TELEGRAM_SENDER_UNMAPPED":
            return DomIQUnmappedSender(message, **common)
        return DomIQAuth(message, **common)
    if response.status_code == 404:
        return DomIQNotFound(message, **common)
    if response.status_code == 409:
        if api_code == "AMBIGUOUS_ITEM":
            return DomIQAmbiguous(message, **common)
        return DomIQConflict(message, **common)
    if response.status_code == 422:
        return DomIQValidation(message, **common)
    if response.status_code == 429 or response.status_code >= 500:
        return DomIQUnavailable(message, **common)
    return DomIQError(message, **common)


def build_domiq_client(settings: Settings) -> DomIQClient | None:
    """Construct the client when the integration is enabled; ``None`` otherwise."""

    if not settings.domiq_enabled:
        return None
    secret = settings.domiq_shared_secret.get_secret_value()
    if not secret:
        return None
    return DomIQClient(
        base_url=settings.domiq_api_base_url,
        shared_secret=secret,
        timeout=settings.domiq_timeout_seconds,
    )


__all__ = [
    "DomIQClient",
    "EXECUTE_PATH",
    "PREVIEW_PATH",
    "build_domiq_client",
]
