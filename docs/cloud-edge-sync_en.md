# Cloud-Edge Sync Protocol (V2 signing)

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

Headers (HMAC V2, mandatory by default since v0.10.38-dev):

| Header | Description |
|---|---|
| `X-Caos-Device` | Edge device label (must match `device_id` in the JSON body) |
| `X-Caos-Timestamp` | Unix seconds as a string; ±300 s clock skew allowed |
| `X-Caos-Version` | Fixed `'2'` |
| `X-Caos-Nonce` / `X-Sync-Nonce` | One-time random string per request (`[A-Za-z0-9_-]{8,128}`); both headers carry the same value when present |
| `X-Caos-Signature` | Lowercase hex of the V2 signature (see material format below) |
| `X-Sync-*` alternative | Business HTTP sync endpoints also accept `X-Sync-Timestamp` / `X-Sync-Version: 2` / `X-Sync-Nonce` / `X-Sync-Signature`; both header styles are verified equivalently |

V2 signature material (five lines joined by `\n`):

```text
CAOS-SYNC-V2
<UPPERCASE METHOD>
<canonical target: percent-encoded path (keeping '/'), query pairs sorted by (key, value) and urlencoded>
<integer timestamp>
<sha256 hex of raw request body bytes>
signature = HMAC_SHA256(secret, material.encode('utf-8')).hex()
```

- **Tamper resistance**: V2 binds method, path (including face names), every query parameter (e.g. `device_id`) and body hash. Changing a query value or path fails verification.
- **Replay protection**: After HMAC and timestamp checks pass, the server atomically claims the nonce in a shared SQLite `sync_nonces` table (unique across threads, processes and restarts within a 360 s TTL). Replaying the same request returns 401. Failed HMAC attempts never claim a nonce, so attackers cannot pre-burn a legitimate client's nonce.
- **Legacy V1 disabled by default**: The old `HMAC_SHA256(secret, f"{timestamp}.{body}")` signature (no nonce/version) returns 401 by default. For temporary migration only, set `CAOS_SYNC_ALLOW_LEGACY=1` or `[Sync] allow_legacy_signature=true`, and turn it back off immediately after upgrading all nodes.
- **Cross-machine Bearer tokens**: Once an HMAC secret is configured, sync endpoints accept a valid V2 signature without requiring each node's local `WebAdmin.token` to match (cross-machine edges naturally have different local Web admin tokens). Routes still enforce device registry & ownership checks via `check_sync_operation`. Conversely, when an HMAC secret is configured, knowing only a static Bearer token without a valid V2 signature is rejected (401) — downgrade replay with a stolen Bearer token is blocked.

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

- Generate a high-entropy `secret`, store it in environment variables or `chmod 600` ini files, and never commit it.
- Use HTTPS across machines; V2 HMAC prevents tampering and replay, but plaintext `http://` still exposes event payloads and biometric templates to eavesdropping.
- Event payloads never contain raw biometric templates; template sync uses encrypted storage (Fernet).

## 8. Topology rules (v0.10.38-dev+)

### 8.1 Supported topologies (single cloud authority)

The cluster always has **exactly one authoritative cloud**:

| Deployment shape | `Deployment.services` | Notes |
|---|---|---|
| Co-located cloud + edge (e.g. Raspberry Pi all-in-one) | `cloud,edge` | Local DB is authoritative. When the `cloud` role is present or `[Sync] endpoint` points back to the local Web port, self-proxying of writes is disabled automatically, preventing self-call recursion and worker-thread pool exhaustion (deadlock). |
| Cloud-only server | `cloud` | Web admin console and sync receiver only |
| 1 cloud + N pure edges on separate machines | Cloud: `cloud` (or `cloud,edge` as master); edges: `edge` | Each edge's `edge.ini` `[Sync] endpoint` points to the single master cloud's `/api/sync/events`. Saving sync settings in the Web UI also writes back to `edge.ini` on split-INI nodes. |

Requirements for multi-edge fleets (checked with warnings by `python deploy/start.py --check`):

1. **Unique `device_id` per edge**: Set a distinct `[Sync] device_id` (and `Kiosk.device_id`) on each edge. Never leave multiple edges on the default `caos-terminal-01`; duplicate labels collide with other devices in the registry and cause config/command isolation to block them.
2. **Ed25519 device keys + admin approval**:
   - Devices are registered as `pending` in `cloud_devices.json` on first contact. Ed25519 `X-Device-*` signatures are verified **before** `cloud_devices.touch` is called, so forged requests cannot pollute the registry.
   - An administrator approves each device to `approved` in the Web device registry. Only `approved` devices may pull/push templates, delete faces, or pull/ack conflict-resolution commands.
   - **Command anti-hijacking**: `/api/sync/commands` and `/api/sync/commands/<id>/ack` require a valid Ed25519 `X-Device-*` signature from an `approved` device (shared HMAC alone is rejected with 403). A device can only pull and acknowledge commands addressed to its own allowed labels (`allowed_device_ids`), never commands belonging to another registered device.
   - **Event/conflict anti-spoofing**: `POST /api/sync/events` and `POST /api/sync/conflicts` run ownership checks for every request (including legacy HMAC-only callers): if `device_id` (in URL or JSON body) belongs to another registered device, the request is rejected with 403.
   - `X-Device-Signature` = base64 Ed25519 signature over `f"{uid}.{timestamp}."` (±300 s window). Edges never overwrite an existing bound label with a raw UID when sending requests without a `device_id` parameter.
3. **Upgrade all nodes together**: V2 and legacy V1 clients are mutually incompatible by default. Upgrade all nodes to >= v0.10.38-dev together rather than running mixed versions long-term.
4. **Shared secrets**: Cross-machine edges must share the cloud's `[Sync] secret` for HMAC V2. On the same host, `ensure_runtime_configs()` aligns `Security.encryptionkey` between `edge.ini` (read by Qt) and `cloud.ini` (read by local Web, sharing the local `biometrics.db`) and fills empty `Sync.token` / `WebAdmin.token` values without overwriting non-empty custom ones.

### 8.2 Unsupported: cross-linked dual masters (A cloud -> B edge AND B cloud -> A edge)

Configuring two `cloud,edge` machines to point at each other creates a **multi-master bidirectional write topology** with no global transaction coordinator.

- Self-proxy loops to the local Web process are now blocked, and `deployment.py` emits a cross-master warning when a `cloud`-role node has an external non-loopback `Sync.endpoint`.
- However, concurrent conflicting writes on two masters will still cause repeated conflict-resolution churn. **Do not deploy cross-linked dual masters in production.** Choose one master cloud and configure every other machine as a pure `edge`.

### 8.3 Biometric factor policy invariants (enforced on all nodes)

- Voice authentication only permits **spoken random digit challenge (`voice_challenge`)**. Free-speech voiceprint (`voiceprint`) templates may still be enrolled/stored, but cannot be saved into an access policy, evaluated as a policy factor (even via dirty DB rows), or used for Web admin login.
- Live edge voice capture only accepts real microphone input and forbids importing WAV files on edge. `record_microphone` checks `probe_microphone` hardware availability first (returning `None` immediately when no physical capture device exists, preventing Linux PipeWire/PulseAudio null sources from returning all-zero dummy WAVs as fake successful recordings) and validates `arecord` exit code plus RIFF header.
- Audio backends: `sounddevice` (PortAudio) is preferred; when `libportaudio2` is absent, capture and playback automatically fall back to system ALSA `arecord`/`aplay` (`alsa-utils`, preinstalled on Raspberry Pi OS), requiring no `sudo` installation of extra shared libraries.
- NFC is a possession factor and is only allowed as an auxiliary factor inside an **`all`** combination (e.g. NFC + signature, NFC + face). Solo NFC and any `any` rule containing NFC are rejected both at policy validation and at runtime.

## 9. Implementation status

- Receiver (`biometrics/sync_server.py`): `POST /api/sync/events` (V2 HMAC + nonce anti-replay + device ownership + `idempotency_key` dedup), `GET /api/sync/stats` (login required), `GET/POST /api/sync/settings` (admin session only; on split-INI edge roles writes back atomically to `edge.ini`).
- Conflicts & commands: `GET/POST /api/sync/conflicts` (GET/resolve require admin session; POST requires V2 + device ownership), `POST /api/sync/conflicts/<id>/resolve` (admin only), `GET /api/sync/commands` and `POST /api/sync/commands/<id>/ack` (V2 + approved-device Ed25519 + ownership).
- Storage: `dd/sync_inbox.db` (WAL: events, conflicts, commands), `sync_nonces.db` (nonce anti-replay table), `cloud_devices.json` (device public keys, fingerprints, bound labels and approval status).
- Configuration: `edge.ini` and `cloud.ini` are separate files; `deploy/launch.py` injects `CAOS_NODE_SERVICES` (effective roles) and `CAOS_RUNTIME_SPLIT_INI=1` into child processes.
