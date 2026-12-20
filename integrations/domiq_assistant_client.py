"""Copy this file into the Telegram Assistant project.

DOMIQAssistantClient signs service requests and calls the DOMIQ assistant API.
It is intentionally synchronous and dependency-light; adapt to your HTTP client
or make an async variant with httpx.AsyncClient if your bot is async.

Usage:
    client = DomiqAssistantClient("https://domiq-api.example.com", secret)
    preview = client.preview("123456789", "add coffee and eggs")
    if not preview["needs_clarification"]:
        result = client.execute("123456789", preview["intent"], "tg:12345")
        print(result["message"])
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any

import httpx

PREVIEW_PATH = "/api/v1/assistant/grocery/commands/preview"
EXECUTE_PATH = "/api/v1/assistant/grocery/commands/execute"
IDENTITY_PATH = "/api/v1/assistant/identities"


class ApiError(Exception):
    """A structured DOMIQ API error."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: Any = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.request_id = request_id


class TransportError(Exception):
    """Network/timeout error; safe to retry with the same idempotency key."""


class DomiqAssistantClient:
    def __init__(
        self,
        base_url: str,
        shared_secret: str,
        *,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.shared_secret = shared_secret
        self.timeout = timeout
        self.last_request_id: str | None = None

    @staticmethod
    def sign(
        secret: str,
        timestamp: str,
        nonce: str,
        method: str,
        path: str,
        body: bytes,
    ) -> str:
        digest = hashlib.sha256(body).hexdigest()
        canonical = f"{timestamp}.{nonce}.{method.upper()}.{path}.{digest}"
        return hmac.new(
            secret.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def serialize(payload: dict) -> bytes:
        """Serialize once; sign and send these exact bytes."""
        return json.dumps(
            payload, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")

    def _headers(
        self,
        method: str,
        path: str,
        body: bytes,
        idempotency_key: str | None,
    ) -> dict[str, str]:
        timestamp = str(int(time.time()))
        nonce = uuid.uuid4().hex
        headers = {
            "Content-Type": "application/json",
            "X-DOMIQ-Timestamp": timestamp,
            "X-DOMIQ-Nonce": nonce,
            "X-DOMIQ-Signature": self.sign(
                self.shared_secret, timestamp, nonce, method, path, body
            ),
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _post(
        self,
        path: str,
        payload: dict,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        body = self.serialize(payload)
        headers = self._headers("POST", path, body, idempotency_key)

        try:
            response = httpx.post(
                self.base_url + path,
                content=body,
                headers=headers,
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            # Do not include the request body or headers in the message.
            raise TransportError(type(exc).__name__) from None

        try:
            envelope = response.json()
        except ValueError:
            envelope = None

        if response.status_code >= 400:
            error = (envelope or {}).get("error", {})
            raise ApiError(
                response.status_code,
                error.get("code", "REQUEST_FAILED"),
                error.get("message", "The DOMIQ request failed."),
                error.get("details"),
                error.get("request_id")
                or response.headers.get("X-Request-ID"),
            )

        if not isinstance(envelope, dict) or "data" not in envelope:
            raise ApiError(
                response.status_code,
                "INVALID_RESPONSE",
                "DOMIQ returned an unexpected response.",
                None,
                response.headers.get("X-Request-ID"),
            )

        self.last_request_id = (envelope.get("meta") or {}).get("request_id")
        return envelope["data"]

    # ------------------------------------------------------------------ API

    def link_sender(
        self,
        telegram_user_id: str,
        email: str,
        *,
        telegram_username: str | None = None,
        telegram_chat_id: str | None = None,
    ) -> dict:
        """Trusted onboarding only. Do not auto-link from normal chat messages."""
        payload: dict[str, Any] = {
            "telegram_user_id": str(telegram_user_id),
            "email": email,
        }
        if telegram_username:
            payload["telegram_username"] = telegram_username
        if telegram_chat_id:
            payload["telegram_chat_id"] = str(telegram_chat_id)
        return self._post(IDENTITY_PATH, payload)

    def preview(self, telegram_user_id: str, text: str) -> dict:
        return self._post(
            PREVIEW_PATH,
            {"telegram_user_id": str(telegram_user_id), "text": text},
        )

    def execute(
        self,
        telegram_user_id: str,
        intent: dict,
        idempotency_key: str,
    ) -> dict:
        return self._post(
            EXECUTE_PATH,
            {
                "telegram_user_id": str(telegram_user_id),
                "intent": intent,
            },
            idempotency_key=idempotency_key,
        )


TEST_VECTOR = {
    "secret": "test-shared-secret",
    "timestamp": "1766260000",
    "nonce": "0123456789abcdef0123456789abcdef",
    "method": "POST",
    "path": PREVIEW_PATH,
    "body": b'{"telegram_user_id":"123456789","text":"add coffee"}',
    "signature": "3806402aa82c0c0278e45d640c933e5a44c5be6af7e4caf64da63d907368dbe7",
}


def verify_signer() -> None:
    actual = DomiqAssistantClient.sign(
        TEST_VECTOR["secret"],
        TEST_VECTOR["timestamp"],
        TEST_VECTOR["nonce"],
        TEST_VECTOR["method"],
        TEST_VECTOR["path"],
        TEST_VECTOR["body"],
    )
    assert actual == TEST_VECTOR["signature"], (
        f"signer mismatch: {actual} != {TEST_VECTOR['signature']}"
    )
    print("DOMIQ signing test vector OK")


if __name__ == "__main__":
    verify_signer()
