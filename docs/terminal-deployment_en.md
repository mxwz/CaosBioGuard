# Terminal Deployment Guide

This document covers only how a `sideUI.terminal` access/attendance machine gets from the factory to the site: **which two builds to produce, how to find the device the first time, how layouts adapt automatically, how the server switches them, what happens when the network drops, and how to change the IP**.

[**简体中文**](terminal-deployment.md) | [**English**](terminal-deployment_en.md)

For general deployment dimensions (offline/online, LAN/public, integrated/split) see [`deployment-modes_en.md`](deployment-modes_en.md); for UI selection and screenshots see [`terminal-ui-selection_en.md`](terminal-ui-selection_en.md).

## 0. The one-paragraph plan

- **One codebase, two builds**: `pure` (recognition only) and `full`; do not split packages by screen size.
- **One config per device**: `layout` defaults to `auto` and is pinned at deployment; `exposure` is decided jointly by the build and the configuration.
- **Layout can be automatic, the backend cannot**: the server may switch layout/purpose but can never turn a pure build into one with a backend.
- **The server is the desired state, the device is the safety net**: offline it uses its local cache and automatic layout, and never refuses to boot just because it cannot reach the server.

## 1. Builds: two versions, not split by size

| Artefact | Entry point | Includes admin console | Applies to |
| --- | --- | --- | --- |
| `CaosBioGuardTerminal` | `packaging/terminal_entry.py` | Yes | Self-managed sites that need on-site people/rule changes |
| `CaosBioGuardTerminalPure` | `packaging/terminal_pure_entry.py` | No; `sideUI.terminal.admin` is excluded at build time | Handover to third parties, showrooms, outsourcing, untrusted sites |

```powershell
# Full build
python -m PyInstaller packaging/edge_terminal.spec --noconfirm --clean

# Pure build (no console code; editing config cannot open a backend)
python -m PyInstaller packaging/edge_terminal_pure.spec --noconfirm --clean
```

Both builds share the same `sideUI.terminal` sources and the same `edge.ini` structure and are version-bumped together; the difference is capability, not screen size.

> At runtime `CAOS_TERMINAL_EDITION=pure` is also a hard gate: even if someone sets `exposure` to `hidden` or passes `--exposure hidden`, the window is still created as `pure` and `AdminConsole` is never instantiated. This solves the "edit the config to escalate privileges on a pure recognition site" problem.

## 2. First deployment: finding the device without an admin backend

> This section describes the product contract for deployment mode; **the current build does not yet include the wizard**. Today you ship a pre-set `edge.ini` (`services=edge`, `[UI] app=terminal`) plus an OS-level static IP, or a deployment script that writes a USB stick; once the wizard and `:8080/setup` are implemented to these fields the on-site steps stay the same.

The pure build has no console, so **first-time configuration cannot depend on it**. The device needs a one-off "deployment mode", which is a different thing from the admin backend:

- Admin backend: daily changes to people, shifts and thresholds; only the `hidden` build has it;
- Deployment mode: appears only on first power-on/reset, configures network, server address, device ID and screen orientation, then exits.

### 2.1 Factory network: static IP first, so it can always be reached

Recommended factory defaults:

```text
NIC       eth0
IP        192.168.50.10
Mask      255.255.255.0
Gateway   192.168.50.1 (optional)
DNS       223.5.5.5 (optional)
```

Set your laptop to `192.168.50.2/24`, connect a cable directly and you can reach the device without site DHCP or a server already in place. Print on the device sticker: MAC, serial number, factory IP, one-time deployment code.

If the site does not allow `192.168.50.x`, change it in deployment mode and only then connect to the site network.

### 2.2 Three ways to enter deployment mode

Pick one per site condition; never enable all at once:

1. **Touch screen**: automatic on first power-on; on a deployed device, tap the top-left corner five times within 5 seconds, or hold the reset key for 8 seconds.
2. **USB**: put `provision.ini` in the root of a USB stick and power on; the device verifies the deployment code and imports it, renaming the file to `provision.done` on success.
3. **Web page**: for headless/no-touch devices, deployment mode listens on `http://192.168.50.10:8080/setup` for configuration from a directly connected laptop; the port closes when deployment mode ends.

Deployment mode may only be entered while "not provisioned" or after a hardware reset; once provisioned, both the web page and the touch gesture stop working so on-site staff cannot wander in by accident.

### 2.3 What deployment mode configures

| Group | Fields | Notes |
| --- | --- | --- |
| Network | Mode DHCP/static, IP, mask, gateway, DNS | Static by default; self-check locally after saving |
| Server | Server address, device registration code/token | May be blank, in which case it runs fully offline |
| Identity | Device ID, position name | Generated from MAC/serial number if left blank |
| Screen | Orientation, layout preview, scaling | `auto` by default; can be pinned on the spot |
| Time | Time zone, NTP | Cross-day attendance depends on correct time |

Three self-checks run before saving: NIC link, gateway ping (if set), server health check (if set). A failed check still allows "save anyway and run offline", but a line is written to the log.

### 2.4 What happens after provisioning

1. Write `[Terminal] provisioned=1` and rotate the one-time deployment code;
2. Restart into the normal recognition view;
3. If a server is configured, report `device_id / mac / version / screen / applied_layout`, and the server marks it "registered";
4. The server may push the first layout policy; the device applies it and acknowledges.

### 2.5 Bulk deployment

On bulk sites prefer USB sticks over tapping each screen:

```ini
# provision.ini in the USB root
[Provision]
setup_code = one-time deployment code
device_id = GATE-B1-01
server_url = https://guard.example.com
enroll_token = on-site registration token

[Network]
mode = static
ip = 192.168.50.10
mask = 255.255.255.0
gateway = 192.168.50.1
dns = 223.5.5.5

[Terminal]
layout = auto
purpose = attendance
```

After importing, the device renames the file to `provision.done` to avoid duplicate imports; on failure it keeps the original file and writes `provision.err`.

### 2.6 First-start layout selection: asked once only

On a new device's first start, a "choose screen layout" page appears before the recognition view:

- The recommended layout for the current screen is highlighted, and after a 10-second countdown the recommendation is used automatically;
- Clicking a card or "Use this layout" confirms immediately; Esc/closing the window also confirms the current selection;
- Confirmation writes `[Terminal] layout=<choice>` and `layout_chosen=1`;
- **It is never shown again** — not after power loss, restart, resolution change or server outage; boot goes straight to recognition.

![7-inch first-start layout selection](screenshots/terminal/19-layout-chooser-7inch.png)
![Landscape first-start layout selection](screenshots/terminal/20-layout-chooser-stage.png)

Factory configuration should explicitly set `layout_chosen=0` so the first boot asks; existing sites upgraded without this key automatically get `layout_chosen=1` so running devices are not interrupted. To reopen the chooser during maintenance you must delete the key by hand (or reset it with a deployment script); the program never asks again by itself.

`--preview` and an explicit `--layout` do not trigger the chooser, so screenshots and debugging are not blocked.

## 3. Automatic layout: normalize first, then fall back

### 3.1 Normalisation rules

At startup the target screen's **available area** (`availableGeometry`, not the physical resolution) is read and normalised into five tiers by short side and aspect ratio:

| Available-area trait | Result | Typical device |
| --- | --- | --- |
| Short side ≥ 650, width ≥ 1100, landscape | `stage` | 15.6–21.5" landscape |
| Height > width, width ≥ 480, height ≥ 720 | `portrait` | 8–10.1" portrait, 7" 600×1024 |
| Width ≥ 760, height ≥ 440, landscape | `compact` | 7–10.1" landscape |
| Otherwise but width ≥ 480, height ≥ 320 | `minimal` | 4–5" embedded |
| Nothing fits | `minimal` | Face recognition only, as a floor |

`layout=auto` follows this table; an explicit `layout=stage/portrait/...` still passes the same minimum-size gate. **When the server pushes a layout the current screen cannot fit, the device does not force it** — it falls back to a readable layout, records `requested → effective` and reports it once online.

Fallback order: requested layout → auto result → `compact` → `minimal` → `portrait` → `stage`. So a 7" screen receiving `stage` lands on `portrait`, and 1024×600 receiving `portrait` lands on `compact`, with no blown-up banners or a picture squeezed to a sliver.

### 3.2 Why the available area

- Windows taskbars and display scaling eat height; a 1920×1080 screen may only offer 1920×1040 of available area;
- Industrial panels sometimes misreport EDID, so the real canvas is smaller after going full screen;
- Multi-monitor deployments must be computed for the screen selected by `--screen N`, not the primary one.

### 3.3 What if adaptation fails while offline

The device protects itself in this order, and no step depends on the network:

1. **Read the last successful layout** (`last_good_layout`). If present, use it even if the server policy is stale.
2. Missing or marked corrupt → compute with `layout=auto` now.
3. Computed layout fails the minimum-size gate → follow the fallback chain down to `minimal`.
4. No first frame within 10 seconds of showing the window, or the process exits abnormally → record one failure; three consecutive failures enter **safe mode**: force `minimal`, keep only face recognition and results, and show "safe mode" in a corner.
5. Safe mode can still be repaired by local deployment mode (reset/USB); the device never bricks because it cannot reach the server.

## 4. Server-side switching: what can change and how it is confirmed

> This section is the interface contract for server policy; **the device already has layout validation and safe fallback**, but the server push channel is not connected yet. When integrating, implement the revision/ACK semantics described here.

### 4.1 Boundaries

| Item | Server-switchable | Notes |
| --- | --- | --- |
| `layout` | Yes | `auto/stage/portrait/compact/minimal`; the device still validates the size |
| `purpose` | Yes | Access/attendance; changes result interpretation, not the capture pipeline |
| `orientation` | Yes | Portrait/landscape, pushed together with `layout` |
| `exposure` | **No** | A privilege decision; a pure build cannot be turned into one with a backend remotely |
| `entry` / PIN | No | Only changeable in the local console, preventing remote escalation |

A pure build rejects any `exposure=hidden` and reports `rejected_reason=edition_pure`.

### 4.2 Policy object

```json
{
  "device_id": "GATE-B1-01",
  "revision": 12,
  "layout": "auto",
  "orientation": "portrait",
  "purpose": "attendance",
  "updated_at": "2026-12-03T10:00:00+08:00",
  "ttl_seconds": 2592000
}
```

`revision` must increase monotonically; the device rejects revisions older than its local cache, preventing server rollback or replay.

### 4.3 Push and acknowledgement

```text
Admin selects a layout on the device page
        │
        ▼
Server increments revision, writes desired state
        │
        ▼
Device heartbeat/poll (30 s) fetches the policy
        │
        ▼
Device validates: edition, layout minimum size, legal purpose
        │
   ┌────┴────┐
   │ Pass     │ Reject
   ▼         ▼
Apply when idle   Keep current, report rejected_reason
   │
   ▼
ACK within 15 s (applied_layout / screen / version)
   │
   ▼
Server marks "effective"; no ACK for 60 s marks "pending/failed"
```

Apply timing must avoid ongoing recognition, authentication and console work; the safest is "apply on the next idle UI restart" rather than rebuilding the window mid-recognition on a full screen.

### 4.4 Status the server page should show

- Desired layout / the actual layout reported by the device;
- Screen available area and DPR;
- Policy revision, push time, ACK time;
- Failure reasons: `layout_too_small`, `edition_pure`, `timeout`, `render_failed`;
- A button: `Restore auto` (pushes `layout=auto`).

### 4.5 When the network is down

- The device keeps the last successful policy and does not lose it when TTL expires; TTL is only used to hint "policy may be stale", never to disable it;
- The server records the push as `pending`, and the device fetches it after reconnecting;
- An offline start always guarantees face recognition first, with layout adaptation failures handled per 3.3, never waiting for the network.

## 5. Changing the IP: start static, two-phase commit

> This section is also a not-yet-integrated flow; the current version changes IP at the OS/deployment-script level with no automatic rollback. When integrating, the 90-second confirmation window below is mandatory.

The initial static IP exists so the device "can always be found"; afterwards it can be changed in deployment mode, the console (full build) or from the server.

### 5.1 The risk of changing IP

Changing the IP cuts the current connection, and the server may never reach the device again. So it cannot be "save and apply"; it must be two-phase:

1. Save the old configuration;
2. Apply the new configuration and start a 90-second rollback timer;
3. Probe the gateway/server on the new IP and report the new address to the server;
4. The server confirms, or a local "confirm working" tap;
5. No confirmation before timeout → restore the old IP automatically and record the failure.

### 5.2 Static → DHCP

- Prefer MAC-based reservations on the DHCP server to avoid address drift;
- After receiving a lease the device reports the new IP;
- The server updates the device address and keeps the old one for 24 hours for troubleshooting.

### 5.3 Change one thing at a time

Change a single variable per step: change the IP, confirm connectivity, then change the server address. Never change IP, gateway and server URL together, otherwise a rollback cannot identify the culprit.

### 5.4 Fully offline with no console

Only deployment mode is left: reset or a USB `provision.ini` to change the network. The pure build offers no web console, but deployment mode's `:8080/setup` works after a reset and closes automatically once configured.

## 6. Security constraints

- Deployment codes are one-time, randomly printed on stickers and rotated after use; the web deployment port only listens in deployment mode.
- Server communication uses HTTPS; the device validates the server certificate and accepts no self-signed exceptions (an enterprise CA can be pre-installed on the intranet).
- Policies carry a revision and reject replay of older ones; requests carry a device token and the server authenticates per device.
- `exposure` cannot be changed remotely; a pure build simply has no console code at build level.
- Every remote push, IP change and rollback is written to the audit log: who, when, old value, new value, result.

## 7. On-site acceptance checklist

1. Cold start with no network: reaches the recognition view, layout correct, face recognition can open the door/clock in.
2. 7" 600×1024: `auto` lands on the `portrait` compact panel; forcibly pushing `stage` falls back and reports.
3. 1024×600: `auto` lands on `compact`; the backend opens and the console does not exceed the screen.
4. 800×480: `auto` lands on `minimal`; run `pure` only and never try to open a backend.
5. Server pushes a new layout: ACK within 15 s and it survives a restart; an illegal layout is rejected and the device stays as it was.
6. Server network down: the device keeps the last layout and a restart is not blocked; the policy is fetched again after recovery.
7. IP change: confirmable within 90 s; without confirmation it rolls back automatically, and the server sees the old address restored.
8. Pure build: setting `exposure=hidden` in `edge.ini` or passing `--exposure hidden` never opens a backend.
9. Three power cycles: no black screen; on failure it reaches `minimal` safe mode.
10. A deployment code fails after one use; `:8080/setup` closes once provisioning completes.

### 7.1 Standby modes, backlight and NFC sector encryption acceptance (optional peripherals, since v0.10.40-dev)

11. **Default regression without accessories**: with `[Presence]` absent and `standby_mode` left at `light` (or unset), light-standby trails, face wake-up and plain NFC behave exactly as before and existing ini files are untouched; the screensaver never contains "touch screen / click mouse / press any key" prompts.
12. **Deep standby rejected without hardware**: without an online LD2410B handshake (or when the serial port is offline/busy in another process), the Qt admin dropdown disables `standby` and refuses to save it to ini. If set at runtime via ini, the process falls back in memory to `light` with a reason logged and never releases the camera.
13. **Deep standby with hardware online and offline recovery** (with LD2410B): once handshake is online, deep standby releases the camera and demo stream, dims backlight to 0 where supported, and draws pure black with a dim clock. Approaching a person **only restores screen and camera — it never records attendance and never triggers `unlock`**. Unplugging the radar mid-standby immediately restores light standby.
14. **Serial anti-seizure**: deliberately pointing `[Presence] port` at a node held open by a third-party process or used by another ini device key must return a busy/conflict status **without opening the port**, leaving the other service's serial communication undisturbed.
15. **Backlight compatibility**: on plain HDMI panels without `/sys/class/backlight`, the hardware panel reports backlight unsupported/non-controllable without crashing and the screensaver overlays normally; on supported panels, wake-up, mode switching and admin entry all restore the original brightness.
16. **NFC encryption policy and anti-downgrade** (with PC/SC or PN532 + M1 S50 card): weak factory keys are rejected; non-empty data blocks are never modified without explicit overwrite consent; plain `uid` binding of an encrypted card is refused with 409; forged `_card_secret` / `nfc_live_secret` in HTTP requests cannot bind or pass verification; saving a single-`nfc` or `any`+`nfc` policy still returns 400, and at runtime pure NFC verification with `override=False` never passes even with the right secret.
17. **PN532 serial anti-seizure and misconfiguration rejection** (since v0.10.41-dev): point `[NFC] uart_port` at a port already assigned to `[Presence]`/`[Fingerprint]` (including a `by-id` symlink resolving to the same tty) or held open by another process on `/dev/ttyUSB*` → card read and write must return `port_config_conflict` or `port_occupied` without opening the port or disturbing the other process; HTTP `check_open_fds=false`/`force=true` cannot bypass it. One-person-one-card check: once a replacement card is enrolled for that person, their previous card is revoked automatically and fails verification immediately, leaving exactly 1 active NFC card on file; manual "解绑/注销此卡" also makes the card fail verification immediately and leaves no active NFC card on file.
18. **One-card-per-person boundary acceptance** (since v0.10.42-dev):
    - **In-place vs replacement**: (1) in-place label edit or in-place plain-to-encrypted upgrade on the same card → reuses the slot, `replaced_count=0`, still 1 card on file; (2) in-place plain `uid` binding on an already-encrypted slot → returns **409** (`payload.code = nfc_downgrade_blocked`), original encrypted card still passes via live secret/challenge while bare `uid` fails; (3) binding a **different physical plain card** (new slot) to replace an old encrypted card → allowed with `replaced_count=1`, old encrypted card fails immediately, only the new plain card remains; (4) in-place secret rotation on an encrypted card (`allow_overwrite=True`, `init_blank_key` off) → succeeds with `replaced_count=0`.
    - **Cross-owner & recycling**: binding a card still owned by A directly to B → **409** (`card_owner_conflict`), card bytes untouched and A's card stays active; after unbinding from A, binding to B succeeds and **B's own previous card is also revoked** (B has 1 card); a previously revoked ownerless card → can be re-issued to another person and passes.
    - **Immediate revocation & validity semantics**: manual unbind before replacement arrives (`POST /api/biometrics/nfc/cards/delete`, body `{"subject", "device_id"}`) → subject's NFC count immediately becomes 0 and every old card fails verification; anonymous requests get 401 and non-admin employee self-unbind is rejected. Never claim automatic date-based expiry (no `valid_until` field exists today).
    - **Topology scope**: on a single host (Qt and Web sharing the same `dd/biometrics.db`), rebinding in Web immediately restricts local Qt verification to the new card. In split topologies (cloud A + edge B/C/D) or cross-linked topologies (cloud A ↔ edge B, cloud B ↔ edge A), each machine's local `biometrics.db` enforces one-card-per-person independently, **revoked cards never "resurrect" via cross-machine sync**, and in **Web "Features" (`/api/features/*`)** card changes now follow **cloud-authoritative + `bio_sync_outbox`** semantics (edge writes proxy to cloud and fail with 503 / zero local writes offline), so **rebinding in cloud Web syncs down to online edges within ~3 seconds and revokes the old card everywhere**. Sector-bind on a local reader and `/api/biometrics/enroll` also enqueue outbox items; only direct non-face/NFC entry in the local Qt panel stays local.
    - **Accidental Qt close & 502 recovery**: pressing `Ctrl+Q` or `Alt+F4` on the desktop exits Qt with code 0; `launch.py` then stops its own 6100 Web child and exits by design (no crash-restart), so 443/8443 proxies return 502. Recover with `setsid nohup .venv/bin/python deploy/launch.py --autostart >> logs/launcher.log 2>&1 < /dev/null &` — **do not restart `caos-https.service` or the 8443 proxy**.

19. **Feature ops, admin password and cloud-edge sync acceptance (v0.10.45-dev)**:
    - **Voice challenge & free-speech ban**: Web login shows password (with account input default `admin`), face, `voice_challenge` and signature; no `voiceRecordBtn` or `data-capture="voiceprint"` in HTML/JS; posting `login_type=voiceprint` to `/login` is rejected and rate-limited; `voice_challenge` challenges expire after 120s and are one-time use (replay fails); biological templates whose `bound_devices` exclude `WEB` (when not `global`) cannot log into Web.
    - **Password revocation and re-grant**: set a role admin's password → they can log in; revoking admin (`make_admin=False`) or blacklisting deletes their hash, bumps `auth_epoch` and returns **401** on their next `/api/*` request; re-granting `make_admin=True` does **not** restore the old password; Settings → Security password change keeps the caller's own session alive and clears `password_cleared`. Password login works on a minimal `config.ini` without a Fernet key.
    - **Anti-lockout & pruning**: an admin with no password and only face left cannot have `face` deleted (**409**); after setting a password, deleting `face` succeeds and prunes `face` from `login_modalities`; self may delete own signature `mouse` channel (other channels survive); self whole-person delete → 403; peer admin feature delete → 403.
    - **Exact source & versions**: with two `device_id` sources for a modality, deleting one exact `device_id` leaves the other intact; deleting signature `touch` channel keeps mouse/touchpad/pen; rolling back to `version=0` updates `bio_templates` to version 0's arrays; deleting when only 1 version remains → **409**.
    - **Batch & partial DOM refresh**: `features.js` contains zero `location.reload`; templates contain no inline `onclick`; batch `set_scope` with `modality='face'` changes only face scope; batch `set_groups` including `admin` returns `partial=True` while applying to regular employees.
    - **Export/import secrets**: exported zip contains no full NFC UIDs, sector keys or `pbkdf2_sha256$` strings; re-importing into a clean DB restores face/signature but restores **no NFC bindings, no password and no implicit admin**.
    - **NFC multi-device scope & sync**: NFC scoped to `devices` (`[A, B]`) participates in factors on A/B and is denied on C; NFC upsert application cleans conflicting local NFC rows in the same transaction (always 1 card per person / owner, no unique-index crash); edge Web writes while cloud is unreachable return **503 with zero local DB change**, and `/api/sync/bio/apply_outbox` ignores `entity='password'` items.
    - **On-site gating & camera recovery**: once local DB updates land, blacklisted or out-of-scope persons are denied by Kiosk/terminal within **~0.5s** (fail-closed on SQL errors, no door unlock / no attendance pass) without per-frame full decryption; after temporary camera device seizure by another process is released, main UI preview recovers to live video automatically.

## 8. Current implementation status

| Capability | Status |
| --- | --- |
| One source tree, `pure`/`full` build entries | Done: `packaging/edge_terminal*.spec` |
| Hard gate on the `pure` build (config `hidden` has no effect) | Done: `edition.py` + lazy imports |
| `layout=auto` normalised from the available area | Done: `pick_layout` |
| Minimum-size validation and fallback for explicit layouts | Done: `layout_fits` / `safe_layout`, with the reason recorded in `TerminalWindow.layout_fallback` |
| First-start layout selection, asked only once | Done: `chooser.py` + `layout_chosen`; after confirmation, power cycles never show it again |
| Deployment mode (touch wizard / USB / `:8080/setup`) | To be integrated, interfaces per section 2 |
| Server policy push and ACK | To be integrated, protocol per section 4 |
| Two-phase IP change with rollback | To be integrated, flow per section 5 |
| First-frame watchdog and `minimal` safe mode | To be integrated, policy per 3.3 |

Suggested integration order: deployment mode first (otherwise a pure build cannot change its network on site), then server policy (otherwise only local configuration is possible), and two-phase IP change last (highest risk).
