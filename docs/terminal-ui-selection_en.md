# Terminal UI Selection Guide

This document answers only three questions: **does this device need a backend, which layout to use, and how to configure it on site**. Every screen comes from the same `sideUI/terminal` code and the same executable; only `exposure` and `layout` in `edge.ini` (never deprecated `config.ini`) differ. All screenshots are offscreen renders from 2026-12, with demo names.

[**简体中文**](terminal-ui-selection.md) | [**English**](terminal-ui-selection_en.md)

> For first power-on (static IP), how the pure build enters deployment mode, how the server switches layouts and how offline fallback works, see [`terminal-deployment_en.md`](terminal-deployment_en.md).

![7-inch pure recognition idle](screenshots/terminal/14-idle-7inch-pure.png)

## 1. First choose the exposure mode: backend or not

| Mode | What is on the device | Who it suits | Cost |
| --- | --- | --- | --- |
| `pure` | Recognition view and results only; admin console, entry, auth sheet and person-database writes are **not created** | Showrooms, gate turnstiles, outsourced sites, handover to third parties | Changing people/thresholds means editing config or swapping the machine |
| `hidden` | Recognition view + hidden entry → PIN/admin face → full-screen console | Self-managed sites that need on-site enrolment and rule tuning | An extra entry and auth layer, and an admin PIN to set |

The `hidden` entry has three choices (`entry`): bottom-right dot `corner`, status bar `statusbar`, fully invisible hot zone `hidden`; gestures are `longpress / tap / double / triple`. Prefer `longpress` on touch screens, `triple` for mouse-driven devices, and `hidden` for showrooms where visitors should not see an entry at all.

`pure` and `hidden` are not tied to screen size — **both run on the same panel**: `exposure` only decides whether a backend is created and `layout` only decides the composition, so they are orthogonal. Except where noted, every size tier below gives both a pure and a backend configuration.

The only exception is the 4–5" `minimal` tier (800×480): although `hidden` can create the console, the console needs about 592 px of height and cannot fit within 480, so it is unusable in practice and only `pure` is recommended there.

**A 7" 600×1024 panel supports both**:

- No backend: `exposure=pure`, the recognition panel automatically switches to the compact arrangement (figures 13/14).
- With backend: `exposure=hidden`, the console runs in narrow mode: the rail shrinks to 64 px icons, subtitles are hidden and attendance rules become a single column, with a minimum width of about 477 px that fits a 600-wide screen (figures 15/16).

## 2. Then choose the layout: the screen decides the composition

| `layout` | Suggested resolution | Device | No backend `pure` | With backend `hidden` | Composition |
| --- | --- | --- | --- | --- | --- |
| `stage` | 1440×900 / 1920×1080 | 15.6–21.5" landscape wall-mounted, floor-standing turnstile | Supported (figure 02) | Supported (figure 01) | Full-screen picture + bottom result banner + 48 px status bar |
| `portrait` | 720×1280 | 8–10.1" portrait access machine | Supported (figure 17) | Supported (figure 03) | Top 58% picture + bottom 42% panel, three columns "in / out / hours" |
| `portrait` (compact) | 600×1024 | 7" portrait attendance machine | Supported (figures 13/14) | Supported (figures 15/16) | Bottom panel keeps only name, large state text, hours |
| `compact` | 1024×600 | 7–10.1" landscape, desktop all-in-one | Supported (figure 04) | Supported (figure 18) | Full-screen picture + 104 px banner + 34 px status bar |
| `minimal` | 800×480 | 4–5" embedded, low-end board | Supported (figure 05) | Not recommended: console needs 592 px height, cannot fit 480 | Picture + one-line result + clock, no status bar |

`layout=auto` selection order: aspect ratio < 1.05 → `portrait`; short side ≤ 500 → `minimal`; short side ≤ 660 or width < 1150 → `compact`; otherwise `stage`. On site it is better to **pin the layout explicitly**, so taskbar or resolution changes cannot make `auto` choose wrongly.

## 3. Two configurations per size tier

Each tier gives the no-backend configuration first, then the backend one; they differ only in `exposure`.

### 3.1 15.6–21.5" landscape: showroom / gate turnstile

A pass opens the gate. Use `pure` when handing the device to a third party who should not change settings; use `hidden` when you operate it yourself and want a long press in the bottom-right corner to reach the backend.

```ini
# No backend
layout = stage
exposure = pure
```

```ini
# With backend
layout = stage
exposure = hidden
entry = corner
entry_gesture = longpress
```

![Landscape without backend, idle](screenshots/terminal/02-stage-pure-idle.png)
![Landscape with backend, pass state](screenshots/terminal/01-stage-hidden-pass.png)

### 3.2 8–10" portrait: office area access

720×1280 portrait, where the three metric columns clearly show in/out times and hours. The no-backend build has only the recognition panel; the backend build has the full console (the hidden entry dot is visible at the bottom right of figure 03).

```ini
# No backend
layout = portrait
exposure = pure
```

```ini
# With backend
layout = portrait
exposure = hidden
entry = corner
entry_gesture = longpress
```

![Portrait without backend, pass state](screenshots/terminal/17-portrait-pure-pass.png)
![Portrait with backend, pass state](screenshots/terminal/03-portrait-hidden-pass.png)

### 3.3 7" attendance machine (no backend): face check-in only

600×1024 with `exposure=pure`; the site offers no admin entry at all, and people and rules are configured by the deployer.

```ini
layout = portrait
exposure = pure
purpose = attendance
```

The idle hint appears only in the large "please face the screen" area of the bottom panel, and no guidance capsule is overlaid on the picture; camera interruptions and similar faults still show a warning strip above the picture.

![7-inch pure recognition idle](screenshots/terminal/14-idle-7inch-pure.png)
![7-inch check-in result](screenshots/terminal/13-attendance-7inch-checkin.png)

### 3.4 7" attendance machine (with backend): rules editable on site

Also 600×1024 with `exposure=hidden`; the console's narrow mode can change shifts and show today's attendance.

```ini
layout = portrait
exposure = hidden
entry = corner
entry_gesture = longpress
purpose = attendance
```

![7-inch console shift rules](screenshots/terminal/15-admin-7inch-attendance.png)
![7-inch console today's attendance](screenshots/terminal/16-admin-7inch-today.png)

### 3.5 7–10.1" landscape: front desk / desktop

1024×600, with a larger share for the picture, suited to mouse operation and manual verification. The pure build has no entry; the backend build keeps a hidden dot at the bottom right, opened by a triple click.

```ini
# No backend
layout = compact
exposure = pure
```

```ini
# With backend
layout = compact
exposure = hidden
entry = corner
entry_gesture = triple
```

![Compact landscape without backend, idle](screenshots/terminal/04-compact-pure-idle.png)
![Compact landscape with backend, idle](screenshots/terminal/18-compact-hidden-idle.png)

### 3.6 4–5" embedded small screen: recognition only

800×480 with a single-line result, suited to a turnstile side panel or a low-end board. This tier **only recommends `pure`**: the console needs about 592 px of height and cannot fit in 480, so even when `hidden` can create it, the full pages cannot be opened.

```ini
layout = minimal
exposure = pure
```

![Minimal screen deny state](screenshots/terminal/05-minimal-pure-deny.png)

## 4. Backend and authentication

Triggering the hidden entry pops up the auth layer: an 8-dot PIN display plus numeric keypad, with physical keyboard support; if an admin face is enrolled you can switch to face verification. The console has 6 pages: overview, people, attendance, parameters, appearance, system, with an unlock state and auto-lock countdown at the top (120 seconds by default) and "Lock and return to recognition" at the top right.

![Auth sheet](screenshots/terminal/06-auth-sheet.png)
![Console overview](screenshots/terminal/07-admin-overview.png)
![Console people](screenshots/terminal/08-admin-people.png)
![Console appearance](screenshots/terminal/09-admin-appearance.png)

On a 7" panel with a backend the console automatically enters narrow mode: a 64 px rail, hidden subtitles, single-column attendance rules and narrower page padding; tables keep horizontal scrolling so the window never exceeds the screen.

## 5. Attendance screens

Attendance and access modes share the capture/recognition pipeline and switch instantly from the console. For decision rules (fixed/flexible/hybrid, in/out windows, state classification) see section 2 of [`terminal-ui_en.md`](terminal-ui_en.md).

![Landscape check-in](screenshots/terminal/10-attendance-stage-checkin.png)
![Portrait check-out](screenshots/terminal/11-attendance-portrait-checkout.png)
![Console attendance](screenshots/terminal/12-admin-attendance.png)

## 6. Screenshot index

| File | Content |
| --- | --- |
| `01-stage-hidden-pass.png` | 1440×900 landscape, pass state |
| `02-stage-pure-idle.png` | Landscape pure recognition idle |
| `03-portrait-hidden-pass.png` | 720×1280 portrait, pass state |
| `04-compact-pure-idle.png` | 1024×600 compact landscape |
| `05-minimal-pure-deny.png` | 800×480 minimal, deny |
| `06-auth-sheet.png` | Hidden-entry auth sheet |
| `07-admin-overview.png` | Console overview |
| `08-admin-people.png` | Console people |
| `09-admin-appearance.png` | Console appearance and deployment info |
| `10-attendance-stage-checkin.png` | Landscape attendance check-in (late) |
| `11-attendance-portrait-checkout.png` | Portrait attendance check-out and hours |
| `12-admin-attendance.png` | Desktop console attendance page |
| `13-attendance-7inch-checkin.png` | 7" check-in (compact panel) |
| `14-idle-7inch-pure.png` | 7" pure recognition idle |
| `15-admin-7inch-attendance.png` | 7" console · shift rules |
| `16-admin-7inch-today.png` | 7" console · today's attendance |
| `17-portrait-pure-pass.png` | 720×1280 portrait, no backend, pass state |
| `18-compact-hidden-idle.png` | 1024×600 compact landscape, with backend, idle |
| `19-layout-chooser-7inch.png` | 7" first-start layout chooser (asked once) |
| `20-layout-chooser-stage.png` | Landscape first-start layout chooser (asked once) |

## 7. Selection checklist

1. **Will people or rules be changed on site?** Yes → `hidden`; no → `pure`.
2. **Screen aspect ratio?** Portrait installation → `portrait`; landscape → choose `stage/compact/minimal` by short side. Apart from 4–5" `minimal`, every tier can be either `pure` or `hidden`, so do not drop the backend just because the panel is small.
3. **Panel width < 660?** Yes → 7" compact panel, showing only name/state/hours.
4. **Touch or mouse?** Touch uses `longpress`; mouse uses `triple` to avoid accidental taps.
5. **600 wide and need a backend?** Use this version's narrow console, minimum 477 px; 1024 height is still recommended so single-column rules can scroll.
6. **Turnstile linkage?** Access mode unlocks by default; attendance mode requires ticking "access linkage".
7. **Several people sharing one device?** The recognition cooldown defaults to 3 seconds and can be tuned on the parameters page.

## 8. Running and packaging

```powershell
# 7-inch, no backend
python -m sideUI.terminal --layout portrait --exposure pure --width 600 --height 1024

# 7-inch, with backend (preview)
python -m sideUI.terminal --layout portrait --exposure hidden --windowed --width 600 --height 1024

# Package: full build (hidden available)
python -m PyInstaller packaging/edge_terminal.spec --noconfirm --clean

# Package: pure build (no console code; setting hidden has no effect)
python -m PyInstaller packaging/edge_terminal_pure.spec --noconfirm --clean
```

Sizes are not split into separate packages: one artefact adapts via `layout`. Capability is split into two builds: `full` / `pure`. Outputs go to `dist/CaosBioGuardTerminal/` and `dist/CaosBioGuardTerminalPure/` respectively.
