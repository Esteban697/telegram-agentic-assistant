# DOMIQ ↔ Telegram Assistant integration guide

**Audience:** the engineer implementing the Telegram Assistant side.
**Contract version:** DOMIQ API `0.1.0`, routes under `/api/v1`.
**Status:** the DOMIQ grocery slice and signed assistant endpoints are implemented
and tested. This guide is the handoff for connecting the existing Telegram
Assistant to them.

---

## 1. Boundary of responsibility

| Telegram Assistant | DOMIQ |
| --- | --- |
| Telegram transport, webhook/polling | Household membership and sender mapping |
| Conversation state and clarification turns | Grocery list persistence |
| Message copy and formatting | Item validation, merging, quantities/units |
| Routing and optional AI intent parsing | Server-authoritative writes, versions, audit |
| Retries at the Telegram level | Idempotent command execution |

The assistant **must not** store a second grocery list or send an application
`user_id` / `household_id`. It sends the Telegram sender ID; DOMIQ resolves the
member server-side.

> If the assistant is the Telegram channel, leave DOMIQ's built-in webhook adapter
> disabled (`TELEGRAM_WEBHOOK_ENABLED=false`). Only one process should receive
> Telegram updates.

```
Telegram  ──►  Assistant (existing bot, conversation state)
                  │
                  │  HTTPS + HMAC
                  ▼
             DOMIQ API  /api/v1/assistant/...
                  │
                  ▼
             household grocery list
```

---

## 2. Prerequisites

On the DOMIQ side:

- The API is deployed and reachable from the assistant over HTTPS.
- `TELEGRAM_SHARED_SECRET` is set to a long random value (same value in the
  assistant's secret store).
- Each household member's numeric Telegram user ID is linked to their DOMIQ
  account (see §4).
- `TELEGRAM_WEBHOOK_ENABLED=false` when the assistant owns Telegram transport.

On the assistant side:

- `DOMIQ_BASE_URL`, for example `https://domiq-api.example.com`
- `DOMIQ_SHARED_SECRET` (same as `TELEGRAM_SHARED_SECRET`)
- A synced clock (NTP) within ±300 seconds
- An HTTP client with a 10–20 second timeout
- A stable JSON serializer (see §5)

The API's OpenAPI snapshot is in [`backend/openapi.json`](../backend/openapi.json).
It contains the paths, request schemas and HMAC header parameters. Response
envelopes are documented here because the endpoints return typed dictionaries.

Regenerate the snapshot after contract changes:

```powershell
cd backend
.venv\Scripts\python -c "import json; from app.main import app; open('openapi.json','w',encoding='utf-8').write(json.dumps(app.openapi(), indent=2, ensure_ascii=False))"
```

---

## 3. Quick local connection test

1. Start DOMIQ (`npm run dev:api` from the repository root).
2. Link a test Telegram ID on the DOMIQ side:

```powershell
cd backend
.venv\Scripts\python scripts\link_telegram.py `
  --email you@example.com --telegram-user-id 123456789
```

3. Send a signed command with the simulator:

```powershell
.venv\Scripts\python scripts\telegram_sim.py `
  --telegram-user-id 123456789 --text "add coffee and eggs"
```

4. Or copy [`docs/domiq_assistant_client.py`](./domiq_assistant_client.py) into the
   assistant project and call `preview` / `execute` against
   `http://localhost:8000`.

Do not point the assistant at the Vite port `:5173`; use the API directly on
`:8000` (or the deployed API URL). Vite's `/api` proxy exists for the PWA only.

---

## 4. Link Telegram senders (operational runbook)

The mapping is one-to-one: **one Telegram account per household member**. It is
stored in `telegram_identities` and is never supplied by the assistant at command
time.

Preferred onboarding: the DOMIQ admin links each member:

```powershell
cd backend
.venv\Scripts\python scripts\link_telegram.py --email alex@example.com --telegram-user-id 111111111
.venv\Scripts\python scripts\link_telegram.py --email sam@example.com  --telegram-user-id 222222222
.venv\Scripts\python scripts\link_telegram.py --list
```

To move a member to a different Telegram account:

```powershell
.venv\Scripts\python scripts\link_telegram.py --unlink --telegram-user-id 111111111
.venv\Scripts\python scripts\link_telegram.py --email alex@example.com --telegram-user-id 333333333
```

The assistant may call the HMAC-protected link endpoint in a **trusted admin
onboarding flow**:

```http
POST /api/v1/assistant/identities
```

```json
{
  "telegram_user_id": "111111111",
  "email": "alex@example.com",
  "telegram_username": "optional",
  "telegram_chat_id": "111111111"
}
```

Response `data`:

```json
{
  "linked": true,
  "created": true,
  "user": {"id": "...", "email": "alex@example.com", "display_name": "Alex"},
  "household": {"id": "...", "name": "Our household", "currency": "EUR",
                "timezone": "Europe/Madrid", "members": ["..."]}
}
```

**Do not auto-link a Telegram ID from an ordinary chat message.** The assistant
cannot prove that the sender owns the email. Use the DOMIQ admin CLI or a one-time
verification flow outside v1.

If the sender is not linked, command endpoints return:

```json
{
  "error": {
    "code": "TELEGRAM_SENDER_UNMAPPED",
    "message": "This Telegram account is not linked to a household member.",
    "details": null,
    "request_id": "..."
  }
}
```

Reply with onboarding copy, not a generic failure.

---

## 5. HMAC authentication

Each `/api/v1/assistant/*` request is signed. The assistant needs the shared
secret; no user cookie is involved.

### 5.1 Headers

| Header | Required | Value |
| --- | --- | --- |
| `X-DOMIQ-Timestamp` | yes | Unix epoch seconds, sent exactly as signed |
| `X-DOMIQ-Nonce` | yes | Unique per HTTP request, 8–128 chars from `A-Za-z0-9._:-` |
| `X-DOMIQ-Signature` | yes | Hex HMAC-SHA256 |
| `Idempotency-Key` | execute only | 8–200 chars from `A-Za-z0-9._:-` |
| `Content-Type` | yes | `application/json` |

### 5.2 Canonical string

```
{timestamp}.{nonce}.{METHOD}.{path}.{sha256_hex(raw_body)}
```

- `path` includes the API prefix and no query string, e.g.
  `/api/v1/assistant/grocery/commands/preview`.
- `METHOD` is uppercase.
- The body hash is over the **exact bytes sent**. Serialize the payload once and
  reuse those bytes for retries.
- The timestamp header value is used verbatim in the canonical string. Do not
  reformat it after computing the signature.
- The signature is hex; lowercase is conventional and accepted.

### 5.3 Test vector (verify your signer)

```
secret     test-shared-secret
timestamp  1766260000
nonce      0123456789abcdef0123456789abcdef
method     POST
path       /api/v1/assistant/grocery/commands/preview
body       {"telegram_user_id":"123456789","text":"add coffee"}

sha256     c76df74ae0cfb19999cfd87f746c6b6f6f20620ee0315413dba8deaa3e2fc61b
canonical  1766260000.0123456789abcdef0123456789abcdef.POST./api/v1/assistant/grocery/commands/preview.c76df74ae0cfb19999cfd87f746c6b6f6f20620ee0315413dba8deaa3e2fc61b
signature  3806402aa82c0c0278e45d640c933e5a44c5be6af7e4caf64da63d907368dbe7
```

The body is compact JSON with keys sorted (`json.dumps(payload,
separators=(",", ":"), sort_keys=True)`). Any valid JSON is accepted as long as
you sign the same bytes you send.

### 5.4 Replay and clock rules

- Every request needs a fresh nonce, including retries.
- A reused nonce returns `401 REPLAY_DETECTED`.
- Timestamps more than `TELEGRAM_ALLOWED_SKEW_SECONDS` (default 300) from the
  server clock return `401 TIMESTAMP_SKEW`.
- A failed signature or stale timestamp does not store the nonce; fix and retry.

### 5.5 TypeScript signing example

```ts
import crypto from "node:crypto";

function sign(
  secret: string,
  timestamp: string,
  nonce: string,
  method: string,
  path: string,
  body: Buffer,
): string {
  const digest = crypto.createHash("sha256").update(body).digest("hex");
  const canonical = `${timestamp}.${nonce}.${method}.${path}.${digest}`;
  return crypto.createHmac("sha256", secret).update(canonical).digest("hex");
}

// Serialize once, sign those bytes, send the same bytes.
const body = Buffer.from(JSON.stringify(payload));
const timestamp = Math.floor(Date.now() / 1000).toString();
const nonce = crypto.randomBytes(16).toString("hex");
const signature = sign(secret, timestamp, nonce, "POST", path, body);
```

---

## 6. Endpoint reference

All successful responses:

```json
{"data": {...}, "meta": {"request_id": "..."}}
```

All errors:

```json
{"error": {"code": "...", "message": "...", "details": ..., "request_id": "..."}}
```

Keep the `request_id` for logs and support. Do not log message text or Telegram
IDs.

### 6.1 Preview a message

```http
POST /api/v1/assistant/grocery/commands/preview
```

```json
{"telegram_user_id": "123456789", "text": "add two oat milks and coffee"}
```

`data`:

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

Preview never writes. It is safe to retry with a new nonce.

For `remove` / `mark_purchased`, the API resolves the item:

- clear match → `needs_clarification: false`; execute the returned intent;
- several matches → `needs_clarification: true` with `candidates`;
- no match → `needs_clarification: true`, empty `candidates`, and a message such
  as “I couldn't find X on the active list.”

Candidate shape:

```json
{
  "id": "0f8a...",
  "display_name": "Coffee",
  "quantity": 1.0,
  "unit": "pack",
  "note": null,
  "status": "active"
}
```

### 6.2 Execute an intent

```http
POST /api/v1/assistant/grocery/commands/execute
Idempotency-Key: tg:123456789:98765
```

```json
{
  "telegram_user_id": "123456789",
  "intent": {
    "type": "add",
    "items": [
      {"name": "Coffee", "quantity": 1, "unit": "item", "note": null}
    ]
  }
}
```

Response `data`:

```json
{
  "action": "add",
  "message": "Added to the shared list: Coffee ×1.",
  "items": ["...resulting grocery items..."],
  "counts": {"active": 1, "purchased": 0},
  "intent": {"...echoed intent..."}
}
```

You may reply with `message` verbatim or adapt the tone. Use `items` / `counts`
if you render your own response.

### 6.3 Idempotency

- Generate one key per user action, e.g. `tg:{update_id}` or
  `tg:{chat_id}:{message_id}`.
- Retry the **same execution** with the same key and the same body bytes. The API
  returns the stored result; the list is not changed again.
- A new user action gets a new key.
- Same key + different body → `409 IDEMPOTENCY_MISMATCH`.
- Same key while the first execution is still running → `409
  IDEMPOTENCY_IN_PROGRESS`; wait and retry the same key.
- Execute without the header → `422 VALIDATION_ERROR`.

Preview and link requests do not take an idempotency key.

---

## 7. Intent reference

```json
{"type":"add","items":[{"name":"Oat milk","quantity":2,"unit":"carton","note":null}]}
{"type":"remove","name":"Bananas","item_id":null}
{"type":"mark_purchased","name":"Coffee","item_id":null}
{"type":"list"}
```

| Field | Rules |
| --- | --- |
| `name` | 1–120 characters; whitespace collapsed |
| `quantity` | > 0, ≤ 9999, up to 2 decimals; number or decimal string |
| `unit` | ≤ 24 chars; common values: `item`, `pack`, `box`, `bag`, `bottle`, `can`, `carton`, `kg`, `g`, `l`, `ml` |
| `note` | ≤ 200 chars; optional distinguishing note |
| `item_id` | Optional; a candidate ID from a preview clarification |

For `remove` and `mark_purchased`, prefer `item_id` when resolving an ambiguity.
It is scoped to the household; an unknown or removed ID returns `404
ITEM_NOT_FOUND`. If you omit it, name matching is used, including an optional
unit qualifier (`remove coffee pack`).

---

## 8. Assistant flows

### 8.1 Add (no confirmation)

```
message: "add coffee and eggs"
  → preview
  → if needs_clarification: (add never does) handle the error
  → execute(preview.intent, key = tg:update_id)
  → reply result.message
```

Adds are applied immediately when the intent is clear, as required by the
product spec. Show the API result; do not report success before the execute
returns.

### 8.2 List

```
message: "what's on the list?"
  → preview
  → execute(preview.intent, key = tg:update_id)
  → reply result.message (or render result.items)
```

The `list` result includes active and purchased items plus counts.

### 8.3 Remove / check-off

```
message: "remove the bananas"
  → preview
  → if needs_clarification:
       store pending candidates in your conversation state
       ask the user to choose (list candidates with unit/note)
       on the next message, map the choice to candidate.id
       build intent = {...pending.intent, item_id: candidate.id}
       execute(intent, key = new update_id)
  → else execute(preview.intent, key = tg:update_id)
```

Never auto-pick from multiple candidates. The API will return `409
AMBIGUOUS_ITEM` if you try.

If you prefer not to store conversation state, ask the user to repeat with the
unit, e.g. `remove coffee pack`, and preview again. The external assistant is the
right place for multi-turn state; DOMIQ does not store it.

### 8.4 Mark purchased

Same flow as removal, with `{"type": "mark_purchased", "name": ...}`. If the item
is already purchased, execute returns a successful result with
`already_purchased: true` and a message saying so. Treat it as success.

### 8.5 Errors and replies

| Condition | Assistant behavior |
| --- | --- |
| `403 TELEGRAM_SENDER_UNMAPPED` | Reply with onboarding (“Ask the household admin to link this Telegram account”). Do not retry. |
| `409 AMBIGUOUS_ITEM` | Show candidates; use `details.candidates` or the preview list; ask; then execute with `item_id`. |
| `404 ITEM_NOT_FOUND` | “I couldn't find that on the list.” Do not retry. |
| `422 VALIDATION_ERROR` | Treat as a bad/unsupported command; reply with help. |
| `401` (signature, skew, replay, missing auth) | Configuration/integration bug. Alert; do not retry blindly. |
| `409 IDEMPOTENCY_IN_PROGRESS` | Wait briefly and retry the same key. |
| `409 IDEMPOTENCY_MISMATCH` | The key belongs to a different action; use a new key for the new action. |
| `409` other / `404` household | Alert and reply with a generic failure. |
| `5xx`, timeout, network | Retry with exponential backoff. For execute, reuse the same key and body; for preview, use a new nonce. After 3 attempts, tell the user to check the list. |
| `503 SERVICE_AUTH_NOT_CONFIGURED` | DOMIQ configuration issue; alert. |

User-facing replies should be short. Use the API `message` where it fits.

### 8.6 Idempotency key strategy

```python
key = f"tg:{update.update_id}"                  # one user action
# or
key = f"tg:{chat_id}:{message.message_id}"      # if update_id is unavailable
```

For a clarification turn, use the **new** message's update/message ID: it is a
new action. Do not reuse the original add/remove key for a different intent.

---

## 9. Reference client

A copyable synchronous client is in
[`docs/domiq_assistant_client.py`](./domiq_assistant_client.py). Copy it into the
assistant project and adapt the HTTP library if needed. It implements signing,
nonce generation, error parsing and the three calls.

```python
from domiq_assistant_client import DomiqAssistantClient, ApiError

client = DomiqAssistantClient(
    base_url="https://domiq-api.example.com",
    shared_secret=settings.DOMIQ_SHARED_SECRET,
    timeout=15,
)

preview = client.preview("123456789", "add coffee and eggs")
if preview["needs_clarification"]:
    reply(preview["message"])
else:
    result = client.execute(
        "123456789",
        preview["intent"],
        idempotency_key=f"tg:{update_id}",
    )
    reply(result["message"])
```

If your bot is fully async, keep the same signing function and use
`httpx.AsyncClient`; the canonical string and headers are unchanged.

The client raises `ApiError(status, code, message, details, request_id)`. Catch it
and follow §8.5.

Minimal handler pseudocode:

```python
async def handle_message(update):
    sender_id = str(update.message.from_user.id)
    text = update.message.text
    key = f"tg:{update.update_id}"

    try:
        preview = client.preview(sender_id, text)
    except ApiError as err:
        return await reply_for_error(update, err)

    if preview["needs_clarification"]:
        save_pending(sender_id, preview)       # your conversation store
        return await reply(update, preview["message"])

    try:
        result = client.execute(sender_id, preview["intent"], key)
    except ApiError as err:
        return await reply_for_error(update, err)

    await reply(update, result["message"])
```

---

## 10. Optional AI intent parsing

The assistant may use its own model to classify text and build intents. If it does:

- Produce exactly the shapes in §7.
- Never invent quantities, units, dates or amounts that the user did not provide.
- Still use `preview` when you need the current list or an ambiguity check.
- The API re-validates everything and remains authoritative.

The DOMIQ deterministic parser is a bounded fallback for simple messages; it is not
a general NLU. The assistant's AI can do better, but the API must not be bypassed.

---

## 11. Security and privacy

- Store `DOMIQ_SHARED_SECRET` in Secret Manager; never in the assistant's repo or
  logs. Rotate it on both sides together.
- Use HTTPS for all calls. The assistant should not call DOMIQ over plain HTTP
  outside localhost development.
- The HMAC is service-to-service; it is separate from the PWA's user session.
- The assistant sends only the Telegram sender ID. Never send an app user ID,
  email or household ID as proof of identity.
- Do not log raw message text, Telegram IDs, grocery contents or the secret. Log
  `request_id`, status, latency and error code.
- The link endpoint is privileged. Do not expose it to end users or auto-link
  arbitrary senders.
- Throttle per Telegram user in the assistant. DOMIQ currently has no per-user
  rate limiter on these endpoints.
- One Telegram account per member; a third email cannot join the household.
- When the assistant owns Telegram transport, keep DOMIQ's built-in webhook
  disabled to avoid two consumers.

---

## 12. Connection checklist

- [ ] `DOMIQ_BASE_URL` points at the API (not Vite).
- [ ] Shared secret matches `TELEGRAM_SHARED_SECRET` on DOMIQ.
- [ ] The signing test vector in §5.3 matches your implementation.
- [ ] Clock is within 300 seconds of DOMIQ.
- [ ] Both members' numeric Telegram IDs are linked; `link_telegram.py --list`
      shows exactly two.
- [ ] An unlinked Telegram account receives onboarding, not a generic error.
- [ ] Add previews and executes; the item appears in the PWA.
- [ ] Both members see the same list.
- [ ] An ambiguous remove is never auto-executed; choosing a candidate `item_id`
      removes exactly the right item.
- [ ] Replaying the same `Idempotency-Key` does not duplicate an item.
- [ ] A stale timestamp and a reused nonce are rejected.
- [ ] 401/403/409/422/5xx paths have replies and alerts.
- [ ] DOMIQ's `TELEGRAM_WEBHOOK_ENABLED=false` when the assistant is the bot.
- [ ] No message text, Telegram ID or secret in logs.
- [ ] The two-member end-to-end test passes from Telegram.

---

## 13. Acceptance test script

With two linked Telegram accounts (A and B):

1. A sends `add coffee and eggs`.
2. A and B both send `what's on the list?` and see Coffee and Eggs.
3. B sends `I bought the coffee`; the list shows Coffee purchased for both.
4. A sends `remove the eggs`; the active list is empty for both.
5. Add two `Coffee` items with different units via the PWA (pack and bag). A sends
   `remove coffee`. The assistant asks which one. A chooses the pack candidate;
   only the pack is removed.
6. Repeat the same Telegram update (simulate a retry) — no quantity increase and
   no duplicate item.
7. Send from an unlinked account — onboarding reply, no write.
8. Send a command after changing the shared secret on only one side — `401`, alert,
   no user-facing success.

---

## 14. Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `401 INVALID_SIGNATURE` | Signature over different bytes than sent, wrong secret, wrong path/method, or timestamp reformatted. |
| `401 TIMESTAMP_SKEW` | Clock drift; resync. |
| `401 REPLAY_DETECTED` | Nonce reused; generate a fresh nonce per request, including retries. |
| `403 TELEGRAM_SENDER_UNMAPPED` | The sender ID is not linked; link the numeric ID (not the username). |
| `409 AMBIGUOUS_ITEM` | Several list items match; ask and execute with `item_id`. |
| `409 IDEMPOTENCY_IN_PROGRESS` | Retry later with the same key. |
| `409 IDEMPOTENCY_MISMATCH` | Same key used for a different body; use a new key. |
| `422 VALIDATION_ERROR` | Intent shape/field invalid; check §7. |
| `503 SERVICE_AUTH_NOT_CONFIGURED` | DOMIQ's Telegram secret/mode is not configured. |
| Connection refused locally | Use `:8000` (API), not `:5173` (Vite). |

---

## 15. Versioning

- All routes are under `/api/v1`.
- Additive fields may appear in responses; ignore unknown fields.
- Breaking changes get a new version.
- The OpenAPI snapshot and this guide move together with the DOMIQ repository.
- DOMIQ's optional Telegram webhook is not part of this integration; it is a
  separate thin adapter for standalone use.
