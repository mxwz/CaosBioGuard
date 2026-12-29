# Packaging notes

[**简体中文**](README.md) | [**English**](README_en.md)

## Windows (kiosk)

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements/requirements-edge.txt -r requirements/requirements-build.txt
.\packaging\build_windows.ps1 -Clean
```

Output: `dist\CaosBioGuardKiosk\CaosBioGuardKiosk.exe`

If the build machine has `~/.insightface/models/buffalo_l`, the spec bundles the models into `_internal/insightface/models/buffalo_l` so the target machine can run offline; a Windows one-directory bundle with models is about 800 MB today. Without bundled models, runtime falls back to `~/.insightface` on the target machine or attempts a download.

Deployment still needs `edge.ini` and/or `cloud.ini` generated on the target machine (never legacy `config.ini`); never bake a configuration containing secrets into the installer. An old `dd/face_database.pkl` can optionally be mounted.

## Windows installer (Inno Setup)

Complete the PyInstaller build first:

```powershell
.\packaging\build_windows.ps1 -Clean
```

After installing Inno Setup, run:

```powershell
.\packaging\build_installer.ps1
```

The script searches for `ISCC.exe` on PATH, in the current user's install directory and in Program Files.

Output: `dist/installer/CaosBioGuardKioskSetup.exe`

## Linux / Raspberry Pi

```bash
python3 -m pip install -r requirements/requirements-edge.txt -r requirements/requirements-build.txt
bash packaging/build_linux.sh
```

On Raspberry Pi use a 64-bit OS with CPU `onnxruntime`; the full-screen kiosk depends on Qt xcb:

```bash
sudo apt install -y libgl1 libegl1 libxkbcommon-x11-0 libxcb-cursor0
```

## Android APK

PySide6 and PyInstaller cannot produce an APK directly. The mobile clients today are the PWA and the WeChat Mini Program; if you need an APK, wrap the existing `mobile/` with Capacitor and install JDK, Android Studio and the Android SDK. Kivy/BeeWare can also build APKs, but both require rewriting the UI and cost more to adapt native vision dependencies. Full flow in `docs/run-modes_en.md`.

## Notes

- The build machine and target machine **must match in architecture/OS** (you cannot build a Linux package on Windows).
- For offline deployment prefer the `buffalo_l` models bundled by the spec; if not bundled, copy `~/.insightface/models` to the target machine in advance.
- Never package `edge.ini`, `cloud.ini` or legacy `config.ini` (they hold tokens/secrets); they are generated on first start. Source deployment remains the recommended primary method.
