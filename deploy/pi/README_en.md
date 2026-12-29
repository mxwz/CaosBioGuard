# Raspberry Pi all-in-one deployment

One Pi runs both the **edge production UI** (`sideUI.terminal`, the default) and the web admin console (`web_admin`), with local SQLite storage and no MySQL / R2 dependency. Windows / Ubuntu / Debian use the same `deploy/launch.py` and `deploy/install.py`; only how system dependencies are installed differs.

[**简体中文**](README.md) | [**English**](README_en.md)

## One-command deployment

```bash
# Models use Git LFS: run `git lfs install` first. Gitee free repos do NOT support LFS downloads — fetch models from GitHub LFS or copy models/ from a deployed host (see README "Quick start").
git clone https://github.com/mxwz/CaosBioGuard.git ~/venvs && cd ~/venvs
bash deploy/install.sh --deps       # create venv (--system-site-packages on aarch64) + apt + pip deps + self-check
bash deploy/install.sh --autostart  # optional: enable official autostart.py on boot
```

Equivalent commands on Windows:

```bat
deploy\install.cmd --deps
deploy\install.cmd --autostart
```

`deploy/install.py` does four things and can be run repeatedly: create runtime directories, generate/complete `edge.ini` and `cloud.ini` (**never creates or edits the deprecated `config.ini`**), check dependencies and models (detects ~131-byte Git LFS pointer files and exits non-zero; pure `services=cloud` does not require `PySide6`), and write the autostart entry on request. PySide6 has no pip wheel on aarch64, so first-time install must pass `--deps` so the venv uses `--system-site-packages` with `apt python3-pyside6.qtwidgets`. If CSI cameras are used and `python3-picamera2` is not preinstalled, run `sudo apt install -y python3-picamera2` first.

## Start / stop

```bash
bash deploy/pi/run_all.sh     # uses xcb when a graphical session exists, offscreen otherwise
bash deploy/pi/stop_all.sh
```

You can also call the unified launcher directly (identical on all three platforms):

```bash
.venv/bin/python deploy/launch.py              # start UI + backend per [UI] app
.venv/bin/python deploy/launch.py --ui kiosk   # temporarily switch back to the demo workbench
.venv/bin/python deploy/launch.py --ui web     # backend only
```

Admin console: `http://<device-ip>:6100/` (`web_admin.app` binds `0.0.0.0` via Waitress; port comes from `cloud.ini` `[WebAdmin] port`, default 6100). For face/voice login from another machine over LAN, browsers require a secure context (HTTPS or localhost): place `dd/tls/cert.pem` and `key.pem` and `deploy/https_proxy.py` serves `https://<device-ip>:8443` (automatically included in labwc autostart when present).

### Edge connected to a remote cloud (one cloud, many edges)

In `edge.ini` set `[Deployment] services = edge`, `[Cloud] enabled = true`, `[Sync] endpoint = https://<cloud-host>/api/sync/events`, `secret` (identical to cloud `Sync.secret`), and a unique `device_id` (never keep the default `caos-terminal-01` on multiple edges). Keep `services` consistent in `cloud.ini` on the same machine. After startup, approve the device in Web console **Device Management** (`/device_management`); command pull/ack require approved-device Ed25519 signature headers.

### Biometric security invariants

Voice authentication requires reading a random numeric challenge (`voice_challenge`); free-reading voiceprint is forbidden as an auth factor. Edge voice enrollment and verification accept **live microphone capture only — WAV file import is forbidden on the edge** (WAV import is allowed only for Web cloud enrollment). NFC may only be an auxiliary factor in an `all` policy (never standalone or in `any`). Before a physical microphone/speaker is attached, hardware probing reports it unavailable truthfully; do not bypass this with file imports.

## Autostart on boot

Available in settings, or from the command line:

```bash
.venv/bin/python autostart.py status|enable|disable
```

The mechanism is chosen automatically: a `.cmd` in the Windows "Startup" folder; an autostart block in `~/.config/labwc/autostart` on Raspberry Pi labwc; `~/.config/autostart/*.desktop` on GNOME and similar desktops; `systemctl --user` with linger on headless servers. Everything only touches the current user's directory, and deleting the file uninstalls it.

## Exiting

Exiting the terminal requires the admin PIN or admin face verification.

## Cameras

The `[Camera]` section adapts automatically with defaults:

```ini
[Camera]
backend = auto     ; auto | usb | csi | gstreamer
index = 0
width = 1280
height = 720
color = auto       ; auto | bgr | rgb | gray
fourcc = MJPG
```

- **USB/UVC**: OpenCV + V4L2 (Linux) / DirectShow (Windows); a device only counts as usable once a real frame is read, so index drift in `/dev/videoN` after replugging is handled.
- **CSI ribbon cameras**: through picamera2, requesting `BGR888` first (zero conversion) and falling back to `RGB888` with channel swapping, avoiding "blue face" colour corruption. CSI initialisation takes about 2 seconds, and the UI waits for the first frame before deciding whether to switch to the demo stream.
- **Most `/dev/video*` nodes on Raspberry Pi are ISP virtual nodes** (`rp1-cfe-*`, `pispbe-*`, `rpi-hevc-dec`), excluded by sysfs name so they are never mistaken for cameras; `color=auto` detects grayscale cameras as `gray`.
- The status bar shows the actual backend/channels/resolution/node (e.g. `csi · BGR · 1280x720 · picamera2 BGR888`), so on-site troubleshooting does not have to guess which port is connected.

## Notes

- Headless (offscreen) runs produce no visible output and only exercise the capture/inference pipeline; use `xcb` or Wayland when a display is attached.
- With no usable camera the built-in demo stream takes over (the scan lines and figure are demo decoration, absent in the production UI).
- Logs: `logs/launcher.log`, `logs/web_admin.log`; `Failed to initialize MySQL` can be ignored in single-machine mode.
