# Cloud-Edge Sync Protocol (v1)

[**简体中文**](cloud-edge-sync.md) | [**English**](cloud-edge-sync_en.md)

## 1. Status quo and coupling problems

In the old implementation the edge talked to MySQL or called the cloud over HTTP directly through `managers.py`. The problems:

1. **Tight coupling**: the edge process held MySQL connection pools and cloud addresses, so business writes failed or blocked whenever the cloud was unreachable.
2. **No idempotency**: a retry after a network timeout could produce duplicate attendance/access events.
3. **No signing**: the sync interface relied on the network boundary alone, so events could be forged or tampered with.
4. **No backoff**: failures retried immediately, creating retry storms whenever the cloud wobbled.
5. **No observability**: failed events had no persisted dead letters, so troubleshooting meant grepping logs.

## 2. New model: outbox → batch push → cloud deduplication

```
Edge business write
   │  (local SQLite transaction)
   ├── business tables (records / events / biometrics)
   └── sync_outbox(event_type, payload, idempotency_key, next_at)
             │
             ▼
       SyncClient.flush()
             │  POST /api/sync/events (HMAC-signed)
             ▼
Cloud deduplicates by idempotency_key → returns accepted / duplicates
             │
             ▼
       mark_acked() / mark_retry(exponential backoff + jitter)
```

Code: `biometrics/sync.py` (`SyncOutbox` / `SyncClient` / `SyncConfig`).

## 3. Request contract

`POST {endpoint}` with `Content-Type: application/json; charset=utf-8`.

Headers:

| Header | Description |
|---|---|
| `X-Caos-Device` | Edge device ID |
| `X-Caos-Timestamp` | Unix seconds; the server allows ±300 s skew |
| `X-Caos-Signature` | Lowercase hex of `HMAC_SHA256(secret, f"{timestamp}.{body}")` |

The body must be **canonical JSON** (`sort_keys=True`, no whitespace separators, UTF-8, no escaping of non-ASCII text):

```json
{
  "device_id": "edge-001",
  "sent_at": 1763500000.0,
  "events": [
    {
      "idempotency_key": "attendance:9f2c...",
      "type": "attendance",
      "payload": {"user_name": "Zhang San", "status": "Normal", "timestamp": "2026-11-18 09:01:00"},
      "created_at": 1763500000.0
    }
  ]
}
```

Response:

```json
{"accepted": ["attendance:9f2c..."], "duplicates": []}
```

- `accepted`: keys newly written in this call;
- `duplicates`: keys that already existed in the cloud and were ignored by idempotency key;
- keys in neither list count as failed and go into backoff retry.

## 4. Retry and dead letters

- Exponential backoff: `min(base_delay * 2^(attempts-1), 3600)` seconds, plus 0–30% jitter.
- `attempts >= max_attempts` marks the row `dead` and keeps it in the outbox for manual replay.
- The edge should call `flush()` every 30–60 seconds; once the cloud recovers it catches up automatically.

## 5. Cloud implementation notes

1. Verify the signature before parsing JSON; a timestamp outside the window is an immediate 401.
2. Put a unique index on `idempotency_key`; an insert conflict is a duplicate.
3. Write the batch's accepted events in a single transaction so partial success cannot happen.
4. Do no heavy work before responding; asynchronous persistence is fine but the key must already be durable.
5. Rate-limit and audit per `device_id`.

## 6. Migration steps

1. Configure `[Sync] endpoint/secret/device_id` on the edge and create `SyncOutbox('./dd/sync_outbox.db')` at startup.
2. After each business write call `outbox.enqueue('attendance', payload)` instead of the direct HTTP call.
3. Have a background thread call `SyncClient.flush()` periodically; show `stats()` and `dead_letters()` in the admin page.
4. Roll traffic over only after `/api/sync/events` is live in the cloud; keep the old direct MySQL path as a read-only fallback.
5. Watch the `acked / retry / dead` metrics and remove the direct connection once stable.

## 7. Security recommendations

- Keep `secret` unique per device, stored in the system keychain/environment, never committed.
- Use HTTPS end to end; sign even on the intranet to hinder lateral movement.
- HMAC only guarantees integrity and origin; it does not replace TLS.
- Event payloads never contain raw biometric templates; template sync uses a separate encrypted channel (Fernet + device public key).

## 8. What cloud-edge-in-one actually looks like (single Pi)

- "Cloud" = the same host's `web_admin` (Flask), listening on `0.0.0.0:6100`, so other devices on the LAN can reach the admin console directly.
- "Edge" = the on-device terminal, pointed at `[Sync] endpoint = http://127.0.0.1:6100/api/sync/events` so it reaches the local service over **loopback** without touching a switch.
- Liveness probe: `GET /api/health` (no login, returns `{"ok": true}`). The third lamp in the edge status bar probes it every 60 seconds; green means the local service is reachable.
- Still to do: the `POST /api/sync/events` receiver (HMAC validation + idempotent insert) and wiring the edge `SyncOutbox`; the repository previously only had the client side in `biometrics/sync.py`.

## 9. Implementation status (v0.4.16-dev)

- Receiver: `biometrics/sync_server.py` implements `POST /api/sync/events` (HMAC validation, idempotent insert by `idempotency_key`), `GET /api/sync/stats` (totals and recent events) and `GET/POST /api/sync/settings` (read/write `[Sync]` after login, one-click secret generation; the secret is only echoed as configured-or-not plus a prefix).
- Storage: `dd/sync_inbox.db` (WAL) with fields `idempotency_key / device_id / event_type / payload / created_at / received_at`.
- Edge: the terminal writes every access/attendance event to both the local event store and `dd/sync_outbox.db`, and a background thread calls `flush()` every 10 seconds; offline it only accumulates and never blocks the UI.
- Secret: `[Sync] secret` is generated by `deploy/install.py` on first install; edge and server on the same host read one `config.ini`, so no extra distribution is needed.
