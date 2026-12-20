# Telegram grocery commands

> Connecting the separate Telegram Assistant project? Start with
> [`../docs/telegram-assistant-integration.md`](../docs/telegram-assistant-integration.md)
> and the copyable [`../docs/domiq_assistant_client.py`](../docs/domiq_assistant_client.py).
> This file is the DOMIQ-side contract reference.

DOMIQ exposes the shared grocery list to the Telegram channel in two ways:

1. **Service API (primary)** — the existing Telegram Assistant calls signed
   endpoints with a Telegram sender ID. The API resolves the sender to a household
   member and executes a previewed grocery intent.
2. **Optional webhook adapter** — a thin built-in bridge for a standalone bot. It
   is disabled by default and is not a replacement for the assistant's
   conversation state.

Neither path accepts an application `user_id` from the client. The Telegram sender
is mapped server-side.

---

## 1. Service authentication (HMAC)

Every `/api/v1/assistant/*` request must be signed with the shared secret
(`TELEGRAM_SHARED_SECRET`).

### Headers

| Header | Value |
| --- | --- |
| `X-DOMIQ-Timestamp` | Unix seconds |
| `X-DOMIQ-Nonce` | Unique per request, 8–128 URL-safe characters |
| `X-DOMIQ-Signature` | Lowercase hex HMAC-SHA256 |
| `Idempotency-Key` | Required for command execution |

### Canonical string

```
{timestamp}.{nonce}.{METHOD}.{path}.{sha256(raw_request_body)}
```

`path` includes the API prefix, for example
`/api/v1/assistant/grocery/commands/preview`.

```python
import hashlib, hmac, json, time, uuid

body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
timestamp = str(int(time.time()))
nonce = uuid.uuid4().hex
canonical = (
    f"{timestamp}.{nonce}.POST."
    f"{path}.{hashlib.sha256(body).hexdigest()}"
)
signature = hmac.new(
    secret.encode(), canonical.encode(), hashlib.sha256
).hexdigest()
```

The raw body must be signed exactly as sent — do not re-serialize after signing.

Replay protection: the nonce is stored in `service_nonces`; a reused nonce returns
`401 REPLAY_DETECTED`. Timestamps outside `TELEGRAM_ALLOWED_SKEW_SECONDS`
(default 300) return `401 TIMESTAMP_SKEW`.

---

## 2. Link a Telegram sender

The mapping is private and one-to-one: one Telegram account per household member.

```http
POST /api/v1/assistant/identities
Content-Type: application/json

{
  "telegram_user_id": "123456789",
  "email": "you@example.com",
  "telegram_username": "optional",
  "telegram_chat_id": "123456789"
}
```

The application user must already be one of the two active household members. The
response includes the user and household, not the raw Telegram ID.

Find your numeric Telegram user ID by messaging **@userinfobot**, or read
`message.from.id` from a Bot API update. Link that ID, not the username.

Local CLI:

```powershell
cd backend
.venv\Scripts\python scripts\link_telegram.py --email you@example.com --telegram-user-id 123456789
.venv\Scripts\python scripts\link_telegram.py --list
.venv\Scripts\python scripts\link_telegram.py --unlink --telegram-user-id 123456789
```

From the project root:

```powershell
npm run telegram:link -- --email you@example.com --telegram-user-id 123456789
```

---

## 3. Preview a command

```http
POST /api/v1/assistant/grocery/commands/preview
Content-Type: application/json
X-DOMIQ-...: signed

{"telegram_user_id": "123456789", "text": "add two oat milks and coffee"}
```

Response `data`:

```json
{
  "intent": {
    "type": "add",
    "items": [
      {"name": "Oat milk", "quantity": "2", "unit": "item", "note": null},
      {"name": "Coffee", "quantity": "1", "unit": "item", "note": null}
    ]
  },
  "summary": "Add Oat milk ×2, Coffee ×1.",
  "needs_clarification": false,
  "candidates": [],
  "message": null
}
```

Remove/purchase previews resolve the target. If the match is ambiguous, the
response has `needs_clarification: true` and candidate items with their unit and
note. Nothing is written during preview.

Supported plain-text commands:

| Message | Intent |
| --- | --- |
| `add two oat milks and coffee` | add |
| `we need coffee and eggs` | add |
| `add two cartons of oat milk` | add with unit |
| `add 2 kg tomatoes` | add with metric unit |
| `add dishwasher tablets, not liquid` | add with distinguishing note |
| `remove the bananas` | remove |
| `I bought the coffee` | mark purchased |
| `check off coffee` | mark purchased |
| `what's on the list?` | list |

The parser handles common number words, plural items, units and `not …` notes. It is
a deterministic fallback; the assistant may instead send a structured intent.
Ambiguous removals are never guessed. A unit qualifier can disambiguate, e.g.
`remove coffee pack`.

The optional webhook also accepts `/start`, `/help`, `/list`, `/add`, `/remove`,
`/bought`, `/purchased` and `/checkoff`.

---

## 4. Execute a command

```http
POST /api/v1/assistant/grocery/commands/execute
Content-Type: application/json
Idempotency-Key: 8f0c2c1e-...
X-DOMIQ-...: signed

{
  "telegram_user_id": "123456789",
  "intent": { "...": "the preview intent" }
}
```

Intent shapes:

```json
{"type": "add", "items": [{"name": "Coffee", "quantity": 1, "unit": "item", "note": null}]}
{"type": "remove", "name": "Bananas", "item_id": null}
{"type": "mark_purchased", "name": "Coffee", "item_id": null}
{"type": "list"}
```

Response `data`:

```json
{
  "action": "add",
  "message": "Added to the shared list: Oat milk ×2, Coffee ×1.",
  "items": ["...the resulting grocery items..."],
  "counts": {"active": 2, "purchased": 0},
  "intent": {"...": "echoed intent"}
}
```

- The same `Idempotency-Key` with the same body returns the stored result and does
  not add duplicates.
- Reusing the key with a different body returns `409 IDEMPOTENCY_MISMATCH`.
- A concurrent request with the same key returns `409 IDEMPOTENCY_IN_PROGRESS`.
- `409 AMBIGUOUS_ITEM` and `404 ITEM_NOT_FOUND` leave the list untouched.
- To resolve an ambiguity reliably, take the candidate's `id` from the preview and
  set `item_id` on the remove/purchase intent. It is scoped to the household.

The idempotency record is written before execution. The grocery writes commit, then
the stored response is completed. If the process dies between those steps, a retry
returns `IDEMPOTENCY_IN_PROGRESS` rather than duplicating the write.

---

## 5. Optional webhook adapter

For a standalone bot (or local testing) without the external assistant:

```env
TELEGRAM_BOT_TOKEN=123:abc
TELEGRAM_WEBHOOK_SECRET=a-long-random-string
TELEGRAM_WEBHOOK_ENABLED=true
```

The API must be reachable over HTTPS from Telegram (Cloud Run, a tunnel such as
ngrok, or your deployment URL). Register the webhook with Telegram:

```powershell
curl.exe "https://api.telegram.org/bot$env:TELEGRAM_BOT_TOKEN/setWebhook" `
  -d "url=https://your-api.example.com/api/v1/telegram/webhook" `
  -d "secret_token=$env:TELEGRAM_WEBHOOK_SECRET"
```

Then link each member's Telegram ID with the CLI above. The webhook:

- verifies Telegram's `X-Telegram-Bot-Api-Secret-Token` header;
- resolves the sender from `telegram_identities` (never from the message body);
- parses and executes clear commands, and replies with a clarification when a
  removal is ambiguous;
- uses `update_id` as the idempotency key so Telegram retries do not duplicate an
  item;
- replies in plain text with the same messages returned by the service API.

If the webhook is disabled, the route returns `404`. When the existing assistant is
in use, leave the webhook disabled and call the HMAC endpoints instead.

---

## 6. Local simulator

The simulator signs requests exactly like the assistant:

```powershell
cd backend
.venv\Scripts\python scripts\telegram_sim.py --telegram-user-id 123456789 --text "add coffee and eggs"
.venv\Scripts\python scripts\telegram_sim.py --telegram-user-id 123456789 --text "remove the bananas"
.venv\Scripts\python scripts\telegram_sim.py --telegram-user-id 123456789 --text "what's on the list?"
```

It previews first, prints the summary, and executes only when no clarification is
needed. From the root:

```powershell
npm run telegram:sim -- --telegram-user-id 123456789 --text "add coffee and eggs"
```

The secret comes from `TELEGRAM_SHARED_SECRET` in `backend/.env`; override it with
`--secret`.

---

## 7. Security notes

- The service identity is separate from the PWA's user session; `/assistant/*` does
  not accept a user cookie.
- Sender-to-member mapping is stored server-side in `telegram_identities`; a request
  cannot choose its household.
- Nonces and timestamps prevent request replay.
- Command execution is idempotent; ambiguous destructive actions are refused.
- The link response and API errors do not expose raw Telegram IDs to end clients.
- Telegram sends the bot token in the request URL; the client logs only the failure
  type, not the URL.
- Production settings refuse the default Telegram secret and require the webhook
  token/secret if the adapter is enabled.

## 8. Not included

- Telegram conversation state across multiple clarification turns (the external
  assistant owns this).
- Voice, photo or document intake.
- AI intent parsing; the deterministic parser is bounded on purpose.
- Unlinking/relinking rules beyond the one-to-one mapping; use the CLI to unlink.
- Pruning old `idempotency_records` (they grow slowly and can be archived later).
