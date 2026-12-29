# Cloud-Edge Data Architecture and Conflict Handling (decision draft)

[**简体中文**](sync-architecture.md) | [**English**](sync-architecture_en.md)

## 1. Deployment shapes

| Shape | Who serves externally | Who the edge connects to | Storage |
|---|---|---|---|
| Single machine (default) | Local backend `0.0.0.0:6100` | Sync disabled | Local SQLite |
| Cloud-edge integrated | Local backend `0.0.0.0:6100` | `http://127.0.0.1:6100/api/sync/events` | Local SQLite (edge + server on one machine) |
| Cloud-edge separated | Cloud `https://…` | `https://cloud/api/sync/events` | Edge SQLite; cloud MySQL (or SQLite) |

Principle: **the edge always initiates the connection to the cloud**; the cloud never connects back to terminals. The edge depends only on HTTP and never connects to a database directly, so switching the cloud between SQLite and MySQL stays transparent to edges.

## 2. Where data lives

| Data | Edge SQLite | Cloud |
|---|---|---|
| Raw access/attendance events | Authoritative writer | Aggregated ledger (append only) |
| Sync outbox | Present | Absent |
| Person records / face templates | Caches only the subset this machine needs | Full master data |
| Face images | May cache thumbnails | Full set (object storage R2) |
| Terminal settings | Local copy | Master configuration (edited in the console) |
| Users/roles/audit | Absent | Full set |

## 3. SQLite or MySQL in the cloud

- ≤ 10 terminals, single site, single backend instance: **cloud SQLite (WAL) + scheduled backups** is enough and the simplest to deploy.
- Multiple sites, several backend instances writing concurrently, an existing MySQL operations practice, or BI/reporting needing direct access: **cloud MySQL**.
- The code abstracts both behind one `Store` interface, switched by `[Cloud] backend = sqlite|mysql`; migration tools do a one-off export/import.

## 4. Offline and sync

Every syncable entity (person, template, setting) carries:

```text
id           stable UUID (no clash even when created offline)
rev          incrementing version
updated_at   hybrid logical clock (HLC: physical time + logical counter)
origin       last modifying device
fields_ver   field-level version (at least updated_at + origin)
deleted      tombstone flag (soft delete, never physical delete)
```

- Edge changes are written locally + to the outbox (`idempotency_key` for idempotency), and a background thread pushes in batches.
- The cloud returns a `server_cursor`, and the edge pulls increments by cursor (including tombstones).
- Event-type data (access records) is append-only and needs no conflict handling, only deduplication by idempotency key.

## 5. Conflict rules

**Field-level LWW (Last-Writer-Wins by HLC)**, with deletion via tombstone:

- Both sides changed the same field: the larger HLC wins; the losing version is written to `conflict_audit` for later review/rollback.
- One side deletes, the other modifies: if the delete is later than the edit, the delete wins; if the edit is later than the delete, it counts as "revival", generating a new rev and an audit record.
- Both sides create the same person: different UUIDs are both kept and the console suggests merging by name + face similarity; **face templates are never merged automatically**, to avoid fusing two people into one.
- Face templates are versioned separately: add/replace generates a new template_id, edges pull the active list, deletion uses a tombstone.

### The user's example

Initially A and B exist; the cloud deletes B and edits A; locally A is edited and C added; the cloud also adds C.

| Object | Result |
|---|---|
| A | Compare HLC per field, the later wins; conflicting fields are audited |
| B | Cloud tombstone → local delete (if B was also edited locally after the delete, it revives and is marked conflicting) |
| C | If both ends generated the same UUID (same device syncing after offline) → merge; with two UUIDs → keep both and let the console suggest a merge |

## 6. Rebinding the cloud to MySQL

1. Export the old database (people, template metadata, events, tombstones, cursors); verify row counts and the primary key set.
2. Create tables in the new database (same `schema_version`), import, and run consistency checks (counts, hashes, sampled face templates).
3. Switch `[Cloud] dsn`; keep the old database read-only for one release cycle so you can roll back.
4. Edges need no change: they keep pushing/pulling by endpoint; unconfirmed outbox entries are replayed and deduplicated by idempotency key.

## 7. First configuration can be skipped

- No cloud configured = single-machine mode: local SQLite runs normally, events still enter the outbox, and the queue has a limit and alarm that never block usage.
- First login shows a guide (what this is / which shape you are in / whether to configure a cloud), skippable with "skip for now";
  configuration can be added any time under "Settings → General → Cloud-edge sync" and takes effect after the edge restarts.

## 8. Process supervision and configuration hot reload (v0.4.19-dev)

- `launch.py` gained a web backend watchdog: a backend exit is restarted with 3/5/10/20/40/60 s backoff; more than 5 restarts in 10 minutes writes `dd/launcher_blocked.json` and stops auto-restart to avoid burning CPU.
- A terminal UI abnormal exit (non-zero return or exception) is restarted with the same backoff and trips the breaker after 6 restarts in 10 minutes; a clean exit (return 0) is not restarted.
- After the breaker trips, recover locally with `bash deploy/pi/wake.sh` (the console no longer offers a one-click wake button).
- The edge sync client periodically reloads its active ini (`edge.ini` on an edge; keep `[Sync]` aligned with local `cloud.ini` on paired hosts): changes to `endpoint` / `secret` are picked up on reload, while **changes to `device_id` or `services` require a process restart** so in-memory identity and process roles stay consistent.
- In separated deployments the cloud should use systemd `Restart=always` for `web_admin`; edges use the same launch watchdog.

## 9. Execution path of conflict adjudication (implemented in v0.4.24)

`/api/sync/conflicts` currently records only "local version / cloud version / type", and `resolve` only changes state without touching the database. Reasons:

- The edge `terminal` maintains only the admin face and does not hold a full person database, so it cannot perform person-level create/update/delete at the edge.
- The cloud page only has metadata snapshots, without feature vectors or images, so it cannot write the cloud database from a snapshot alone.
- The cloud cannot connect back to the edge, so the adjudication must be executed by the edge on its next poll.

Proposed execution path:

1. The console writes the decision into `sync_commands` (`device_id`, `type=face_conflict_resolve`, `object_key`, `resolution`).
2. The edge sync thread polls `GET /api/sync/commands?device_id=...` (HMAC-signed) for unexecuted commands.
3. The edge applies the command to its local cache: `use_remote` deletes/overwrites the local pending item; `keep_local` keeps it and pushes again.
4. The result is sent to `POST /api/sync/commands/<id>/ack`, the cloud writes an audit record, and failures are retried with a reason.
5. Only after a successful ack is the conflict marked resolved, so "clicked in the console but data never moved" cannot happen.

Today `keep_local` / `use_remote` do issue `sync_commands`; the edge polls every 10 seconds, executes and acks, and the conflict becomes resolved only after a successful ack. A manual "mark as handled" remains for cases where no database change is needed.
