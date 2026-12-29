<div align="center" markdown="1">
  <img src="https://img.icons8.com/fluency/150/000000/facial-recognition-scan.png" alt="Edge Icon"/>
  <h1>👁️ Caos BioGuard - Edge AI Device</h1>
  <p><strong>The Ultra-Fast Edge AI Sensory</strong></p>

  <p>
    <img src="https://img.shields.io/badge/AI_Engine-InsightFace-FF6F00?style=for-the-badge" />
    <img src="https://img.shields.io/badge/Deep_Learning-PyTorch-EE4C2C?style=for-the-badge&logo=pytorch&logoColor=white" />
    <img src="https://img.shields.io/badge/GUI-PySide6-41CD52?style=for-the-badge&logo=qt&logoColor=white" />
    <a href="./LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue?style=for-the-badge" /></a>
  </p>

  [**简体中文**](README.md) | [**English**](README_en.md) | [**Back to Main**](../README_en.md)
</div>

---

## 🌟 Core mission

As the system's "sensory terminal", the **edge device** is deployed at physical entrances such as turnstiles, doors or attendance machines. Backed by edge computing, it delivers **millisecond-level face matching** and **liveness anti-spoofing interception** even on weak or disconnected networks.

---

## 🗂️ Current structure

| Path | Purpose |
|---|---|
| `sideUI/terminal/` | Production terminal UI (the default): four layouts, `pure`/`hidden` exposure, attendance rules, admin console |
| `sideUI/kiosk/` | Earlier kiosk UI (feature-frozen, demo/compatibility), five tabbed pages |
| `sideUI/dd/`, `sideUI/face_images/` | Local runtime data and cached face images |

Detailed docs: [terminal-ui.md](../docs/terminal-ui_en.md), [terminal-ui-selection.md](../docs/terminal-ui-selection_en.md), [terminal-deployment.md](../docs/terminal-deployment_en.md).

## 🔮 Feature highlights

<table>
  <tr>
    <td><b>⚡ Ultra-fast AI inference</b><br>Deeply integrates <code>InsightFace</code> (`buffalo_l`), with automatic CPU/CUDA provider selection, completing feature extraction and high-dimensional vector matching in a blink.</td>
    <td><b>🛡️ Industrial-grade anti-spoofing (FAS)</b><br>A lightweight PyTorch liveness network resists HD photos, screen replay and 3D masks, with <code>strict/degraded/off</code> policies.</td>
  </tr>
  <tr>
    <td><b>🍓 Raspberry Pi adaptation</b><br>CSI cameras go through <code>picamera2</code>; USB cameras use V4L2/DSHOW. Serial defaults and resource paths are detected automatically by <code>platform_utils.py</code>.</td>
    <td><b>🔄 Asynchronous engine</b><br>Built on <code>PySide6</code>: UI rendering, capture, tracking and inference run in separate threads, so recognition stays smooth.</td>
  </tr>
  <tr>
    <td><b>🔊 Immersive interaction</b><br>Modern dark UI with live tracking boxes and <code>pyttsx3</code> local voice feedback ("Checked in", "Recognition failed").</td>
    <td><b>🗄️ Offline-capable</b><br>Local SQLite plus a sync outbox. If the cloud is unreachable, recognition continues and events are re-uploaded silently once the network returns.</td>
  </tr>
</table>

---

## ⚠️ Important runtime notice (avoiding stutter)

> **First-run warning**:
> **Offline-first with local SQLite — MySQL is NOT required for an edge to run**: the edge recognises faces and stores records locally even if the cloud is offline. When enabling cloud sync (`[Cloud] enabled=true`), set `Sync.endpoint` in `edge.ini` to the reachable cloud `/api/sync/events` with a matching `Sync.secret` and approve the device on the cloud. Sync uploads asynchronously from the outbox queue with backoff: if the network or cloud is unreachable, events stay queued locally and backfill after recovery without blocking recognition. For a fully offline site keep `[Cloud] enabled=false` (and `endpoint` empty).

### How to start

*   **Production terminal UI (default)**:
    ```bash
    python -m sideUI.terminal
    ```
*   **Production terminal UI, windowed preview**:
    ```bash
    python -m sideUI.terminal --preview --windowed --width 1024 --height 600
    ```
*   **Earlier kiosk UI** (feature-frozen, demo/compatibility):
    ```bash
    python -m sideUI.kiosk.app
    ```
*   **Whole edge host via the unified launcher** (recommended, starts backend + UI per `[Deployment] services`):
    ```bash
    python deploy/launch.py
    ```
*   **Raspberry Pi edge**:
    ```bash
    bash deploy/pi/run_all.sh
    ```

---

## 📄 License

The core edge code (UI and local inference) is open-sourced under the **[Apache License 2.0](LICENSE)**.

Because it uses `PySide6` (LGPLv3), note when distributing commercially:
*   If you package this program as standalone software (e.g. `.exe`) or flash it into hardware sold externally, you must comply with LGPLv3 obligations on dynamic linking and user-replaceable libraries.
