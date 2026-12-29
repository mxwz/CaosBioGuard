# CaosBioGuard migration tool

This directory holds **migration code only**; migration packages are written to `migrations/` in the repository root by default, which `.gitignore` already excludes.

Goal: one command does "back up → package", and where the network allows, "push to the target machine → restore remotely"; if SCP/SSH is unreachable the package still stays on the local machine and can be carried on a USB stick or network drive.

[**简体中文**](README.md) | [**English**](README_en.md)

## Quick commands

Run these from the repository root:

```bash
# Back up and package only
python -m deploy.migrate backup

# Inspect a package summary
python -m deploy.migrate inspect migrations/caos-migrate-xxx.tar.gz

# Restore locally (overwrites dd/, face images and uploads; restores edge.ini / cloud.ini by default; legacy config.ini in old packages still restored with a hint)
python -m deploy.migrate restore migrations/caos-migrate-xxx.tar.gz --yes

# Push to a target machine and restore remotely (the target needs the same code and deploy/migrate)
python -m deploy.migrate push pi@192.168.1.20 --apply

# Stop the target first, then restore (Linux target with deploy/pi/stop_all.sh)
python -m deploy.migrate push pi@192.168.1.20 --apply --stop-remote --target-dir /home/pi/venvs

# Windows target, where the Python command may just be python
python -m deploy.migrate push user@192.168.0.30 --apply --remote-python python --target-dir C:/CaosBioGuard
```

Even if SSH/SCP fails, `push` first generates `migrations/*.tar.gz` locally and prints the manual restore command.

## What the package contains

```text
manifest.json                  # source host, role, version, per-file sha256
payload/
  edge.ini / cloud.ini         # contains secrets; included if present, mode set to 600 where possible
                             # (legacy config.ini is packed only when neither split ini exists)
  data/dd/                     # records.db, sync_*.db, admin_face.npz etc.
  data/sideUI/dd/
  data/sideUI/face_images/
  data/web_admin/uploads/
```

**Not included**:

- Source code: the target machine does its own `git clone`;
- `.venv/`: not portable across OS/CPU architectures;
- `dd/instance.lock`, `dd/instance.json`, `dd/launcher_blocked.json`: machine-local state;
- `logs/`: excluded by default; add `--include-logs` when needed.

SQLite databases are copied consistently with `sqlite3.Connection.backup()` first, so backups work while the service is running; ordinary files are copied directly. With many face images and uploads the package gets large, which is normal.

## What restore does

1. Checks the PID in the target's `dd/instance.json` and refuses to overwrite while an instance is still running by default;
2. Takes a `migrations/caos-rollback-*.tar.gz` snapshot of the target first by default;
3. Verifies the sha256 of every file in the package;
4. Replaces `dd/`, `sideUI/dd/`, `sideUI/face_images/` and `web_admin/uploads/`;
5. Restores `edge.ini` / `cloud.ini` by default. If the target has a stale ini at root that is absent from the package (e.g. a cloud-only package restored onto a former edge), that stale file is **moved into `migrations/retired-config-*/`** instead of deleted so it cannot override `node_config_path()` (`edge.ini` takes precedence). Add `--no-config` to leave all target ini files untouched;
6. Deletes the restored lock files and breaker markers.

Restore never starts the service. Run a preflight after restoring:

```bash
python deploy/start.py --check
```

## Three migration scenarios

### Cloud migration

- If the cloud uses local SQLite: run `backup` and restore to the new cloud directly;
- If the cloud uses MySQL + R2: this tool migrates only local `dd/` and upload/face files; MySQL needs `mysqldump --single-transaction` separately and R2/S3 buckets are synced on their own;
- The new cloud must use a new unique `cloud_id`, and `[Sync] secret` must match all edges.

### Edge migration

- Replacing hardware while keeping device identity: keep the same `device_id` and never bring up both machines at once;
- New device, new identity: change the `device_id` after restoring;
- If the old machine still boots, wait for its outbox to drain first; if it is dead, restore `sync_outbox.db` directly and the cloud deduplicates by idempotency key.

### Mixed migration

Fixed order: **stop writes/back up → new cloud → update endpoint/secret per edge and re-upload → retire the old cloud**.

## Notes

- `edge.ini` / `cloud.ini` contain `[Security] encryptionkey`, the sync secret and database passwords. Treat migration packages as sensitive: never post them in chats or commit them to Git.
- `[Security] encryptionkey` must match the old data, otherwise encrypted fields in the old database cannot be decrypted.
- Never overwrite cloud MySQL with an edge's `dd/records.db`.
- When migrating across Windows/Linux or x86_64/arm64, source and data can move but `.venv` must be rebuilt on the new machine.
- Best to stop the service before restoring; the tool refuses a target whose PID is still alive, and `--force` is only for cases where you are sure overwriting is acceptable.

## Code structure

- `core.py`: backup, packaging, verification, restore, direct SCP push;
- `__main__.py`: the four subcommands `backup` / `inspect` / `restore` / `push`;
- `__init__.py`: migration package format version.
