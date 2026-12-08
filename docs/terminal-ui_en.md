# Terminal UI (`sideUI.terminal`)

A next-generation on-device interface for access machines, turnstiles and wall-mounted screens. Unlike the older `sideUI.kiosk` layout ("top bar + 208 px left navigation + five tabs on one screen"), here **the recognition view owns the whole screen and settings exist only in a separate admin console**, so small 7" and 10" panels are never squeezed by a settings area.

[**简体中文**](terminal-ui.md) | [**English**](terminal-ui_en.md)

> For on-site selection (whether you need a backend, which layout to use, the six combinations and screenshots) see
> [`terminal-ui-selection_en.md`](terminal-ui-selection_en.md).
> For first deployment, static IP, server-side layout switching and offline fallback see
> [`terminal-deployment_en.md`](terminal-deployment_en.md).

Code layout:

| File | Responsibility |
| --- | --- |
| `sideUI/terminal/tokens.py` | Layout enum, `Metrics` dimensions, terminal-specific QSS |
| `sideUI/terminal/config.py` | `[Terminal]` config section (extends `KioskConfig`) |
| `sideUI/terminal/view.py` | The four recognition views |
| `sideUI/terminal/widgets.py` | Video stage, result banner, hidden entry, auth sheet |
| `sideUI/terminal/admin.py` | Full-screen admin console, enrolment dialog |
| `sideUI/terminal/auth.py` | Admin PIN (PBKDF2), admin face template, auto-lock |
| `sideUI/terminal/shell.py` | Main window, hidden-entry wiring, capture/inference threads |
| `sideUI/terminal/demo.py` | Synthetic picture when no camera is present (preview, walkthrough) |
| `sideUI/terminal/app.py` | Command-line entry point |

## 1. Two exposure modes

| `exposure` | Recognition view | Backend entry | Admin console |
| --- | --- | --- | --- |
| `pure` | Recognition only, no settings at all | **Does not exist** | Not created |
| `hidden` | Recognition only | Corner / status bar / invisible hot zone | Opens full screen after authentication |

`pure` is not "hide the buttons": `SecretEntry`, `AdminAuthSheet` and `AdminConsole` are never instantiated, and no shortcut can reach the backend at runtime. Use this mode where the device must only recognise and must not be touchable (showrooms, gate turnstiles, outsourced sites).

`hidden` does create the entry and the auth sheet; after authentication a `QStackedWidget` switches to the admin console, and locking returns to the recognition view, which itself keeps no admin state.

`exposure` is orthogonal to `layout`: `stage / portrait / compact` can each run `pure` or `hidden` from the same build, changing configuration only. The one exception is the 4–5" `minimal` tier (800×480): the admin console needs about 592 px of height and cannot fit in 480, so that tier is only recommended with `pure`.

### 1.1 Access versus attendance

`purpose` decides how recognition results are interpreted; capture, inference and the person database are fully shared:

| `purpose` | Behaviour after a pass | Result text |
| --- | --- | --- |
| `access` | Open immediately, drive the relay as configured | Access granted / Denied |
| `attendance` | Compute check-in, check-out or outing by shift rules | Checked in / Checked out / Outing recorded |

Switch it in "Admin console → Attendance → Operating purpose"; one tap takes effect immediately and writes back to `[Terminal] purpose` with no restart, and the recognition view switches to attendance text and statistics. You can also edit the config and start that way.

## 2. Attendance rules

Attendance does not hard-code "nine to six"; it is split into four composable elements, and fixed, flexible and hybrid are just three common presets.

### 2.1 The four elements

| Element | Configuration | Effect |
| --- | --- | --- |
| Check-in window | `attendance_in_open` / `attendance_in_close` | Only the **first** face scan inside the window counts as check-in; earlier shows "too early" (not stored), later only records an entry/exit |
| Latest check-in | `attendance_in_deadline` + `attendance_grace_minutes` | Beyond it is late; `attendance_late_check=0` disables lateness |
| Check-out window | `attendance_out_open` / `attendance_out_close` | Only scans inside the window count as check-out; earlier counts as an outing, later only records an entry/exit without refreshing the check-out time |
| Required hours | `attendance_required_hours` | 0 = time points only; >0 = due check-out is `max(out-window open, check-in + hours)` |

Day boundaries are cut by `attendance_day_cutoff` (default 05:00): a 02:00 scan belongs to the previous working day and does not become a new day's check-in. When the out-window close is not later than its open, it automatically rolls to the next day (for example a night shift of 18:00–02:00).

### 2.2 Three modes

| Mode | Key configuration | Behaviour |
| --- | --- | --- |
| `fixed` | `required_hours=0`, lateness checked | Check in before 09:00, check out after 18:00; a 17:30 scan is only an outing, not a check-out |
| `flexible` | `required_hours>0`, lateness off by default | Only whether enough hours were worked; out-window open is merely "earliest possible check-out" |
| `hybrid` | `required_hours>0` | Uses the later of the fixed closing time and the required hours, covering both "clock out on time" and "stay the full duration past the point" |

Examples (`precision=second`):

- Flexible 10 hours, check in 07:30 → check out 17:30 is normal; 17:29:59 counts as 1 second early.
- Fixed 09:00/18:00: check in 08:50 and out 18:05 is normal; a 09:16 check-in is 16 minutes late.
- Hybrid with 18:00 close + 10 hours: check in 09:00, out 18:30 is 30 minutes early; out 19:01 is normal.
- Out-window 18:00–23:00, a 01:00 next-day scan is neither a check-out nor a new day's check-in, just one entry/exit; the day has only a check-in, so the day closes as early leave (missing check-out).

### 2.3 State definitions

At day close (or when queried) the two punches and the rules produce exactly one state:

| State | Rule | Notes |
| --- | --- | --- |
| Pending | Before the in-window closes, no punch | Not yet the moment to classify |
| On duty | Has check-in, no check-out, out-window not closed | Live state, not a final verdict |
| Normal | Check-in + check-out; check-in no later than deadline + grace; check-out no earlier than due - early grace | The only state counted as normal attendance |
| Late | Check-in later than deadline plus grace, check-out normal | Shows late minutes/seconds |
| Early leave | Check-out earlier than due beyond early grace; or out-window closed with no check-out | A missing check-out also counts as early leave |
| Late + early | Both conditions hold | Shows both durations separately |
| Absent | In-window closed with no valid check-in: no punches all day, only a check-out punch, or check-in outside the window | A check-out punch alone cannot stand |

Additional conventions:

- **Check-in only, no check-out**: shows "On duty" until the out-window closes, then becomes "Early leave (missing check-out)" — it does not hang indefinitely.
- **Check-out only**: not attendance; judged absent with the note "missing check-in".
- **Repeated scans**: a scan after check-out only refreshes the check-out time (recomputing hours) and records an entry/exit; scans after the out-window close only record entry/exit and no longer change the check-out time.
- Late/early within grace is treated as normal, while the raw seconds are still stored for payroll.
- Leave, time-off-in-lieu and overtime approval are not the terminal's job; it only reports factual states.

### 2.4 Whether to unlock

With `attendance_unlock=0` attendance only records and does not open the door; with `1`, a pass in attendance mode also calls `HardwareManager.unlock()`, which suits combined attendance/access machines.

Attendance data lives in a separate `dd/attendance.db`:

- `attendance_days`: per "working day + person", stores in/out times, late/early seconds, entry/exit count, state and notes;
- `attendance_logs`: the stream of every scan, including check-in / check-out / outing / reset / out-of-window entry/exit.

Access events still go to `dd/kiosk_events.db`, and the two record sets do not interfere.

## 3. The four recognition layouts

| `layout` | Typical device | Composition |
| --- | --- | --- |
| `stage` | 15.6–21.5" landscape wall-mounted / floor-standing | Full-screen picture + bottom result banner + 48 px status bar |
| `portrait` | 7–10.1" portrait access machine | Top 58% picture + bottom 42% result panel; panel width < 660 switches to the 7" compact arrangement |
| `compact` | 7–10.1" landscape / desktop | Full-screen picture + 104 px compact banner + 34 px status bar |
| `minimal` | 4–5" embedded / low-end board | Picture + one-line result + clock, no status bar |

On 8–10" panels such as 720×1280, `portrait` shows three columns of "in / out / hours"; when the panel is narrower than 660 (typically a 600×1024 7" screen) it automatically switches to the compact arrangement: **only the name, large state text, hours and bottom statistics**, dropping the three metric columns, supplementary notes and extra copy, with font sizes recomputed from the panel width so three columns of digits do not shrink into small text on a narrow screen.

With `layout=auto` the choice is made from the target screen's `availableGeometry` (taskbar/scale already excluded) using the short side and aspect ratio:

1. Aspect ratio < 1.05 → `portrait`
2. Short side ≤ 500 → `minimal`
3. Short side ≤ 660 or width < 1150 → `compact`
4. Otherwise → `stage`

An explicit `layout` still passes a minimum-size gate: `stage` needs at least 1100×650, `portrait` 480×720, `compact` 760×440, `minimal` 480×320; if it does not fit it falls back through `compact → minimal → portrait → stage` and records `requested → effective` in `TerminalWindow.layout_fallback`, so a server-side push of a layout that cannot fit a 7" screen cannot cause a black screen or overflow.

All font sizes, corner radii and paddings are derived from the short side by `tokens.metrics_for(w, h, layout, ui_scale)`, and resizing the window reflows in real time; `ui_scale` scales everything up or down on the same panel (1.0 is the baseline).

## 4. Hidden entry

In the `hidden` tier the entry is controlled by three `[Terminal]` keys:

| Configuration | Values | Notes |
| --- | --- | --- |
| `entry` | `corner` / `statusbar` / `hidden` | Bottom-right dot / right side of the status bar / fully invisible hot zone |
| `entry_gesture` | `longpress` / `tap` / `double` / `triple` | Hold 1.1 s / single / double / triple tap |
| `entry_visible` | `0` / `1` | When 0 the entry is transparent and only the hot zone remains |

Recommended combinations:

- Touch-screen access machine: `entry=corner` + `longpress` (prevents accidental touches; a progress ring is drawn while held)
- Mouse-driven desktop: `entry=corner` + `triple`
- Nothing visible at all: `entry=hidden` + `longpress`

Triggering the entry opens the auth layer: dimmed full screen + centred card, 8-dot PIN display + 3×4 numeric keypad, supporting physical number keys, backspace, enter and Esc; if an admin face is enrolled an extra "Face verification" button appears.

## 5. Administrator authentication

PIN:

- Stored as PBKDF2-SHA256 (200,000 iterations, random salt) in `[Terminal] admin_pin`
- Reads legacy `[Kiosk] admin_pin` and historical plaintext for compatibility, and upgrades to a hash on the first successful verification
- Length 4–8 digits; five consecutive failures lock for 30 seconds (in memory only, cleared by restart)
- First use (no PIN) walks through "set PIN → confirm PIN"

Face:

- The template is stored in `dd/admin_face.npz` (`embedding/quality/ts/version`, file mode 0600)
- **Never written into the access person database**; used for 1:1 comparison only, default threshold 0.55
- Enrolment captures a single frame and saves it automatically; quality below 0.40 is rejected outright. The enrolment panel is a modal layer inside the admin console rather than a separate system window, and the camera is released as soon as capture finishes
- Entering the admin console releases the main recognition camera and stops background detection; leaving it restores recognition capture
- It can be removed at any time on the "System" page, after which the auth layer no longer shows the face button

Auto-lock: `admin_idle_timeout` defaults to 120 seconds (range 30–900), with a countdown at the top of the console; any mouse, wheel, keyboard or touch event extends it, and on timeout it returns to the recognition view.

## 6. Admin console

A 104 px hand-drawn icon rail on the left (narrowing to 84 px below 1000 px width, and to 64 px with subtitles hidden below 760 px); all five pages live in a scroll area:

- **Overview**: four metrics (today's entries / passes / rejects / registered people), recent events, live picture, engine and camera status
- **People**: search, enrol a face, delete, template list
- **Attendance**: access/attendance mode switch, shift system (fixed/flexible/hybrid, in/out windows, latest check-in, required hours, late/early grace, day cutoff, second-level precision, unlock toggle), today's attendance summary and states
- **Parameters**: match threshold, liveness mode and threshold, recognition frame rate (every frame / 15 / 10 / 5 / 3 fps, default every frame), cooldown, picture mirror; the "Camera position" card below switches between multiple devices with instant preview (see 6.1)
- **Appearance**: four themes (Deep Space Teal / Aurora Violet / Molten Gold / Morning Mist) plus the current deployment shape
- **System**: version, device, layout, exposure mode, entry, engine, database, admin face; change PIN, enrol/remove the admin face, auto-lock timeout

### 6.1 Multi-camera switching and preview

When a USB camera and a Raspberry Pi CSI camera are both attached, the camera card on the "Parameters" page selects the position:

1. Entering the page enumerates once automatically (trying frames per device in a background thread without disturbing the recognition view); after plugging or unplugging, press "Re-detect" to refresh;
2. The dropdown lists **devices that actually deliver frames**, with Raspberry Pi ISP virtual nodes and drifting indices already filtered out;
3. Selecting any device shows a small live preview (640×480 at about 15 fps) to confirm the position; if the selection is the device already in use the preview reuses the main stream instead of seizing the device twice;
4. "Apply this camera" writes `[Camera] backend/index` and restarts the main capture thread on the spot, no program restart needed; `[Kiosk] camera_index` is only mirrored for old-version compatibility and is no longer an independent write path.

The camera card is the **only write path** for the position parameter: the old kiosk UI (`--ui kiosk`, demo/compatibility mode, feature-frozen) only displays the effective position and no longer offers a numeric field, so "changed the index in the old UI but the process still started the device from `[Camera]`" can no longer fail silently.

The preview thread and the main capture thread are mutually exclusive: page changes, locking and leaving the console all release the preview handle first, guaranteeing a single capture owner per device at any moment.

"Lock and return to recognition" is at the top right, with a lock button also at the bottom of the left rail.

Below 760 px window width (7" 600×1024) narrow mode kicks in: the rail is 64 px with icons only and no subtitles, the attendance "operating purpose + shift system" switches from two columns to stacked rows, rule forms go from two columns to one, page padding shrinks from 26 px to 12 px, and the whole console needs about 477 px minimum, so it never overflows a 600 px wide screen.

## 7. Configuration example

```ini
[Terminal]
purpose = access                 ; access = door control / attendance（switchable live in the console）
layout = auto
exposure = hidden
entry = corner
entry_gesture = longpress
entry_visible = 1
mirror = 1
ui_scale = 1.0
admin_idle_timeout = 120
admin_pin =
admin_face_threshold = 0.55
admin_face_liveness = degraded
window_width = 1280
window_height = 800

; Attendance rules (effective when purpose=attendance)
attendance_shift = fixed              ; fixed / flexible / hybrid
attendance_in_open = 07:00:00         ; in-window opens; only the first scan inside counts as check-in
attendance_in_deadline = 09:00:00     ; latest check-in, later counts as late
attendance_in_close = 12:00:00        ; in-window closes, later only records entry/exit
attendance_out_open = 18:00:00        ; out-window opens, only scans inside count as check-out
attendance_out_close = 23:59:00       ; out-window closes; 02:00 means it rolls to the next day
attendance_required_hours = 0.0       ; 0 = time points only; >0 = due check-out is check-in + hours
attendance_grace_minutes = 10         ; late grace
attendance_early_grace_minutes = 0    ; early-leave grace
attendance_day_cutoff = 05:00:00      ; early-morning punches before this belong to the previous working day
attendance_precision = second         ; second / minute
attendance_late_check = 1             ; 0 = do not judge lateness (common for flexible shifts)
attendance_unlock = 0                 ; 1 = also unlock on a pass in attendance mode
```

`layout`, `exposure`, `entry` and `entry_gesture` are read at startup and need a terminal restart after changes; runtime parameters such as theme, thresholds and liveness mode are changed in the console, take effect immediately and are written back to the config.

## 8. Running and packaging

From source:

```powershell
python -m sideUI.terminal --layout stage --exposure hidden --entry corner
python -m sideUI.terminal --exposure pure --windowed --width 1024 --height 600
python -m sideUI.terminal --preview          # no camera/inference, UI only
```

Common flags: `--layout/--exposure/--entry/--gesture/--theme/--screen/--width/--height/--windowed/--fullscreen/--preview/--allow-escape`.

Packaging:

```powershell
python -m PyInstaller packaging/edge_terminal.spec --noconfirm --clean
```

The output is `dist/CaosBioGuardTerminal/`, independent of the older `edge_kiosk.spec`, and both can be distributed side by side.

## 9. Screenshots

`docs/screenshots/terminal/` holds offscreen walkthrough renders (sample names and numbers are demo data):

| File | Content |
| --- | --- |
| `01-stage-hidden-pass.png` | 1440×900 immersive landscape, with backend, pass state |
| `02-stage-pure-idle.png` | Same size, no backend, idle |
| `03-portrait-hidden-pass.png` | 720×1280 portrait, with backend, pass state |
| `17-portrait-pure-pass.png` | 720×1280 portrait, no backend, pass state |
| `04-compact-pure-idle.png` | 1024×600 compact landscape, no backend, idle |
| `18-compact-hidden-idle.png` | 1024×600 compact landscape, with backend, idle |
| `05-minimal-pure-deny.png` | 800×480 minimal, deny state (pure only) |
| `06-auth-sheet.png` | Hidden-entry auth sheet |
| `07-admin-overview.png` | Admin console overview |
| `08-admin-people.png` | Admin console people page |
| `09-admin-appearance.png` | Admin console appearance and deployment info |
| `10-attendance-stage-checkin.png` | Attendance · landscape check-in (with lateness hint) |
| `11-attendance-portrait-checkout.png` | Attendance · portrait check-out and hours |
| `12-admin-attendance.png` | Admin console shift system and today's attendance (with state column) |
| `13-attendance-7inch-checkin.png` | 600×1024 7" check-in (compact panel) |
| `14-idle-7inch-pure.png` | 600×1024 7" no backend, idle |
| `15-admin-7inch-attendance.png` | 7" with backend · shift rules (single column) |
| `16-admin-7inch-today.png` | 7" with backend · today's attendance |
| `19-layout-chooser-7inch.png` | 7" first-start layout chooser |
| `20-layout-chooser-stage.png` | Landscape first-start layout chooser |

Regenerate:

```powershell
python scripts/render_terminal_previews.py
```

The script copies a real `config.ini` into a temp directory before rendering and never touches the on-site configuration; under offscreen rendering animations do not complete on their own, so the script stops them and sets the reveal flags of the result banner and portrait panel to 1.

## 10. Tests

```powershell
python -m pytest tests/test_terminal_ui.py tests/test_attendance_rules.py -q
```

Coverage: layout selection, metric scaling, `pure` creating no backend objects, `hidden` creating the entry and auth layer, PIN hashing and legacy plaintext upgrade, failure lockout, admin face 1:1 comparison, auto-lock timing; plus fixed-shift check-in/late/outing/check-out/reset, flexible-shift completion, the attendance unlock switch, and the 7" portrait panel switching to the compact arrangement automatically.

Attendance decisions are a pure functional service, and the tests drive it with fixed timestamps rather than the real clock.

## 11. Relationship to the old kiosk

- Reused: `sideUI.kiosk.data` (config, event store, subject store), `sideUI.kiosk.workers` (capture/inference/task pool), `ui_kit` (theme and common widgets), `biometrics`, `hardware`
- Not reused: the window and page structure of `sideUI.kiosk.app`
- The old entry point `python -m sideUI.kiosk.app` and `packaging/edge_kiosk.spec` are unchanged and can coexist on the same machine, so each site can start whichever it needs

## 12. Bottom status bar and persistent buttons

The bottom line of the recognition view is the status bar: device name / three status lamps / version and FPS, left to right.

### 12.1 The three lamps (left to right)

| Position | Name | Green | Grey |
| --- | --- | --- | --- |
| Left | Face engine | Model loaded and able to recognise | Not loaded or failed to load |
| Middle | Camera | Video stream delivering frames | Not connected / no frames (picture shows the demo state) |
| Right | Cloud-edge service | Cloud-edge sync channel connected | Not configured or not connected (local mode, still works) |

Two green and one grey is a normal state: engine and camera fine, cloud-edge not attached, and local recognition and unlocking are unaffected. Hovering over the status bar shows the same text, so you do not need the docs to interpret it.

### 12.2 "Administrator" and "Exit" buttons

Both stay at the right end of the status row, on the same horizontal band as the lamps, with text labels and translucent outlines; they do not compete with the picture when idle and brighten on hover.

| Button | Short press | Long press |
| --- | --- | --- |
| Administrator | Hints "hold for 1 second to open the console" | Holding 1.1 s opens admin authentication |
| Exit | Opens the admin PIN dialog and exits only on success | Holding 10 s force-quits (a yellow progress bar fills at the bottom of the button) |

The distinction matters because the two sit side by side: text plus different gestures prevents accidental taps, so the admin entry is not opened casually and exit is not triggered by mistake.

### 12.3 Picture mirroring

`[Terminal] mirror` controls horizontal flipping and defaults to `0` (off, so the picture matches what the eye sees and detection boxes have the same orientation). It only suits "front camera used as a mirror" cases; keep it off when the access machine faces the lane. The "Picture orientation" control on the console's "Parameters" page takes effect immediately after saving.

### 12.4 Detection and tracking are two separate paths

Boxes on the recognition view are driven by the **tracking thread**, not by waiting for inference:

| Thread | Responsibility | Frequency |
| --- | --- | --- |
| Capture | Produce frames | Camera frame rate (about 15–20 fps) |
| Tracking (`sideUI/terminal/tracking.py`) | Template matching + velocity prediction, Haar re-acquisition when needed, emits the box | Every frame |
| Inference (`InferenceWorker`) | Detect face, features, matching, liveness | About once per second |

Inference results are only used to "calibrate/replace the template": a result is adopted only when it is fresh (< 0.6 s) and far from the current box, otherwise it does not overwrite — a stale box from a second ago would drag a tracked box back, which looks like stuttering. If tracking fails to match for 5 consecutive frames it first extrapolates by velocity, then attempts a Haar rescue, and only hides the box when that fails, waiting for the next inference to rebuild it.
