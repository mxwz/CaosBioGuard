# Raspberry Pi all-in-one deployment

One Pi runs both the **edge production UI** (`sideUI.terminal`, the default) and the web admin console (`web_admin`), with local SQLite storage and no MySQL / R2 dependency. Windows / Ubuntu / Debian use the same `deploy/launch.py` and `deploy/install.py`; only how system dependencies are installed differs.

[**简体中文**](README.md) | [**English**](README_en.md)

## One-command deployment

```bash
git clone <repo> ~/venvs && cd ~/venvs
bash deploy/install.sh --deps       # create venv + apt deps + pip deps + self-check
bash deploy/install.sh --autostart  # also install autostart on boot
```

Equivalent commands on Windows:

```bat
deploy\install.cmd --deps
deploy\install.cmd --autostart
```

`deploy/install.py` does four things and can be run repeatedly: create runtime directories, fill missing `config.ini` sections (`[UI]/[Camera]/[Startup]/[WebAdmin]/[Security]`), check dependencies and models, and write the autostart entry on request. PySide6 has no pip wheel on aarch64, so the venv must use `--system-site-packages` plus `apt python3-pyside6.qtwidgets`.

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

Admin console: `http://<device-ip>:6100/` (the server always binds `0.0.0.0`; `[WebAdmin] host` only affects display).

## Autostart on boot

Available in settings, or from the command line:

```bash
.venv/bin/python autostart.py status|enable|disable
```

The mechanism is chosen automatically: a `.cmd` in the Windows "Startup" folder; an autostart block in `~/.config/labwc/autostart` on Raspberry Pi labwc; `~/.config/autostart/*.desktop` on GNOME and similar desktops; `systemctl --user` with linger on headless servers. Everything only touches the current user's directory, and deleting the file uninstalls it.

## Exiting

- **Ctrl+Q** (either case) exits immediately without an admin PIN, a fallback for a forgotten PIN;
- The round "exit" hot zone in the bottom-right corner also force-quits on a **3-second long press** (with a progress ring to prevent accidental taps);
- Exiting from inside the console still requires the admin PIN/face check.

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
