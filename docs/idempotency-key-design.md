# Idempotency-Key — design note (no code yet)

Status: proposal, 2026-12-06. Nothing here is implemented. It reviews
`alembic/pending/f8a9b0c1d2e3_idempotency_keys.py` and says how to release it without a boot
migration.

## 1. Problem

A client that times out, loses network, or double-taps can send the same create request twice.
For money and stock documents that means a duplicate payment, order, collection or invoice.
Some modules already defend themselves: expenses have their own `idempotency_key` column, and
supplier invoices and journal postings have per-document checks. The rest do not. One generic,
optional header gives every write endpoint the same protection.

## 2. Contract

- **Header:** `Idempotency-Key: <client value>`. Optional. The value is 1–255 printable ASCII
  characters, and a UUID v4 is recommended. Without the header, an endpoint behaves exactly as it does today.
- **Scope of a key:** user + endpoint + key. The same key from another user, or for another
  endpoint, is a different key.
- **First request:** runs normally, and its final status code and JSON body are stored.
- **Replay** (same key, same payload, first request finished): the stored status and body are
  returned unchanged, with the header `Idempotent-Replayed: true`. Nothing runs again, so there
  are no new rows, stock moves, WhatsApp messages or notifications.
- **Same key, different payload:** `422` with
  `{"code": "IDEMPOTENCY_KEY_REUSED", "message": "This Idempotency-Key was used with a different request"}`.
- **Same key while the first request is still running:** `409` with
  `{"code": "IDEMPOTENCY_IN_PROGRESS"}` and `Retry-After: 2`. The client retries and then gets the replay.
- **What gets stored:** only `2xx` responses and deterministic `4xx` validation errors (`400`, `404`, `409`, `422`).
  A `5xx` or a crash stores nothing (the row is deleted), so a retry runs for real.
- **TTL:** 24 hours from the first request. After that the key is free again. Expired rows are
  ignored on lookup and purged.

## 3. Storage: review of the pending migration

The table in `f8a9b0c1d2e3_idempotency_keys.py` is a good base:
`(id, organization_id, user_id, endpoint, idempotency_key, request_hash, state, response_status,
response_body, created_at, expires_at)`, with `UNIQUE (user_id, endpoint, idempotency_key)`, an index on
`expires_at`, and CASCADE from organizations and users.

Changes needed before release:

1. **`down_revision` is stale.** It points at `e7f1a2b3c4d5`. The current heads are `w1a2b3c4d5e6` on
   `cloudflare-container` and `c3d4e5f6a7b8` on `main`. Re-point it to the real head at release time.
2. **`endpoint` stores the route template** (`POST /orders/{order_id}/payments`). The same key
   reused for two different orders would then replay the first order's payment. Either store the
   concrete path (`POST /orders/abc…/payments`) or include the path parameters in `request_hash`.
   Recommendation: concrete path in `endpoint` (≤ 200 chars is enough for our ids).
3. **Stuck `in_progress` rows.** A worker killed mid-request leaves `in_progress` forever, so every
   retry gets 409 until the TTL ends. Add a lease: treat `in_progress` older than 60 s as
   abandoned and let the next request take it over (an `UPDATE … WHERE state='in_progress' AND
   created_at < now()-'60s'` that claims the row). This needs no extra column.
4. **`request_hash`:** sha256 of canonical JSON (sorted keys, no whitespace) of the parsed body
   plus the query string. Multipart uploads are out of scope (see §4).
5. **`response_body` size:** responses here are JSON documents of a few KB. Cap the stored body at
   256 KB. If a response is larger, the row is not stored and a retry runs again; log it.

### Decided fixes (one line each)

1. **Stale `down_revision`:** at release, set it to the output of `alembic heads` on the
   release branch (today `w1a2b3c4d5e6` on `cloudflare-container`), and keep `_exists()` so a
   hand-created table makes it a no-op.
2. **Template vs. actual path:** store the concrete request path (`request.url.path`, e.g.
   `POST /orders/<id>/payments`) in `endpoint`, never the route template.
3. **Stuck `in_progress`:** a row `in_progress` for more than 60 s is abandoned, and the next
   request with that key claims it (`UPDATE ... WHERE state = 'in_progress' AND created_at < now() - interval '60 seconds'`).
4. **Response size cap:** store `response_body` only if it is at most 256 KB; a larger
   response is not stored (the row is deleted), so a retry runs again. Log it.

## 4. Endpoints (first wave)

| Endpoint | Why |
|---|---|
| `POST /orders` | order, stock hold, optional invoice and payment in one call |
| `POST /orders/{id}/payments` | money |
| `POST /customers/{id}/payments`, `POST /payment-receipts` | money |
| `POST /customer-payments/collections`, `POST /deliveries/collections/customer`, `POST /deliveries/{id}/collections` | money collected in the field, the mobile app retries most |
| `POST /deliveries/collections/{id}/reconcile` | already safe by state (a second call gets 400); the header just turns that into a clean replay |
| `POST /invoices`, `POST /invoices/orders/{id}/invoice` | invoice numbers and stock |
| `POST /supplier-payments` | money out |

Not included: GET/DELETE, file uploads (multipart), auth endpoints, and PATCH (an edit is naturally
idempotent).

## 5. Request flow

1. Middleware or dependency: no header, so do nothing. A header on a non-listed endpoint is ignored.
2. In its **own short transaction**, `INSERT … ON CONFLICT (user_id, endpoint, idempotency_key) DO NOTHING
   RETURNING id`.
   - **Inserted:** we own the key. Run the endpoint.
   - **Conflict:** read the row.
     - `completed` and same hash: replay.
     - Different hash: 422.
     - `in_progress` and fresh: 409.
     - `in_progress` and older than 60 s: claim it and run.
     - Expired: delete it and insert again.
3. The endpoint runs in its normal transaction. After it commits, the result is written to the
   key row (`state='completed'`, status, body) in a second short transaction. If writing the result
   fails, delete the row; a retry runs again, and the business-level checks (state machines,
   row locks) still stop real duplicates.
4. On a `5xx` or an exception, delete the key row.

The key row is deliberately **not** in the business transaction. Otherwise a concurrent duplicate
would wait on the business row locks instead of getting a quick 409.

## 6. Concurrency

The unique constraint decides the winner. Two simultaneous requests with the same key: one
inserts, and the other sees the conflict and gets 409 `IDEMPOTENCY_IN_PROGRESS`, then replays on
retry. Different keys never block each other. The existing locks (`lock_for_payment`, collection
row lock, firm lock) keep protecting requests sent with **different** keys or no key.

## 7. Rollout without a boot migration

The container runs `alembic upgrade head` on boot, so the table must not appear through
`alembic/versions/` until it is reviewed.

1. **Release A (code, flag off):** the code ships behind `IDEMPOTENCY_ENABLED=false`, plus a
   `table_available()` check that caches only a positive answer, the same pattern as
   `voided_archive_available`. If the flag is off or the table is missing, the header is ignored and
   behaviour is unchanged.
2. **Create the table by hand:** run the reviewed `CREATE TABLE` / `CREATE INDEX` SQL in the
   production console after a backup. Equivalent SQL goes in `alembic/pending/` next to the
   migration. This is additive: a new, empty table with no locks on existing tables.
3. **Turn it on:** set `IDEMPOTENCY_ENABLED=true` in the environment (no deploy). The FE / app
   start sending the header on the endpoints in §4.
4. **Release B (housekeeping):** move the migration to `alembic/versions/` with the correct
   `down_revision`. Its `_exists()` guard makes it a no-op where the table already exists.
5. **Purge:** a daily job, or the existing reminder sweep, runs
   `DELETE FROM idempotency_keys WHERE expires_at < now() - interval '1 day'` in batches.

Rollback: set the flag to false (the header is ignored at once). Dropping the table is optional,
since no business data lives there.

## 8. Tests to write with the code

1. No header: behaviour identical (existing suites pass unchanged).
2. Same key + same body twice: one row created, the second response is byte-identical with
   `Idempotent-Replayed: true`, and no second receipt, stock move, WhatsApp or notification.
3. Same key + different body: 422 `IDEMPOTENCY_KEY_REUSED`, and nothing created.
4. Same key, other user or other endpoint (or other order id in the path): runs independently.
5. Two concurrent requests with the same key (threads): exactly one runs, and the other gets 409, then a replay.
6. First request fails with 500: no row kept, and the retry runs.
7. First request gets 400 (validation): the replay returns the same 400.
8. Stale `in_progress` (> 60 s): the next request takes over.
9. Expired key (> 24 h): runs again as new.
10. Flag off, or table missing: the header is ignored, and the endpoint works.
11. Tenant isolation: a key from firm A is never visible to firm B.
12. Purge removes only expired rows.
