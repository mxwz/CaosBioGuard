# Baidu Face Offline SDK Integration

This document records the Windows bridging approach for the Baidu face offline recognition SDK in CaosBioGuard, its current implementation status and the licensing acceptance boundary. Official documentation:

https://ai.baidu.com/ai-doc/FACE/Yk37c1opz

[**简体中文**](baidu-face-sdk-integration.md) | [**English**](baidu-face-sdk-integration_en.md)

## 1. SDK capabilities

The Baidu Windows C++ SDK provides face detection, tracking, feature extraction, RGB/NIR/depth liveness, 1:1 comparison, 1:N search, a local face library and user group management; the core class is `BaiduFaceApi`.

The local Windows C++ SDK has been extracted to (external material is kept under `TEMP/` and not committed):

```text
TEMP/baidu_face_SDK/extracted/Windows_Cpp_8.4/FaceOfflineSdk
```

Key directories:

- Headers: `FaceOfflineSdk/include/baidu_face_api.h`, `struct_info.h`;
- face_scene headers: `face_scene/include`;
- OpenCV headers: `third_party/opencv-win/include`;
- x64 import library: `FaceOfflineSdk/lib/x64/BaiduFaceApi.lib`;
- x64 runtime DLLs: `x64/`;
- Model directory: `models/`;
- Licence directory: `license/`.

## 2. C ABI bridge

Python `ctypes` cannot call C++ class member functions directly, so the project exposes a stable C ABI in `vendor_wrappers/baidu_face`:

- `caos_bdface_create` / `caos_bdface_destroy`;
- `caos_bdface_init` / `caos_bdface_is_authorized`;
- `caos_bdface_detect`;
- `caos_bdface_extract`;
- `caos_bdface_compare`;
- `caos_bdface_rgb_liveness`.

The wrapper converts the uint8 image passed from Python into an OpenCV `cv::Mat` and calls `BaiduFaceApi`. Every entry point catches C++ exceptions so none crosses the ABI boundary and crashes the process.

The Windows build currently succeeds with:

```powershell
.\vendor_wrappers\baidu_face\build.ps1
```

Producing:

```text
vendor_wrappers/build/baidu_face/Release/caos_bdface.dll
```

## 3. Python adapter

`biometrics/adapters/baidu_face.py` provides `BaiduFaceSDKAdapter`:

- Loads the C ABI with `ctypes.CDLL`;
- Loads Baidu runtime DLLs via `os.add_dll_directory`;
- Initialises the model directory and checks authorisation;
- Converts a Baidu `Feature` into the standard `BioTemplate`;
- Supports same-origin feature comparison within the SDK;
- Supports RGB silent liveness results;
- Is registered in `VendorAdapterRegistry`, selected automatically when the vendor is `baidu`.

The sample plugin entry point is in `plugins/available/baidu_face/` and can be installed and loaded through the plugin registry.

## 4. Current licensing status

This device has not completed a formal licence activation. The official demo and the adapter check both return licence-related errors, so real-device offline recognition acceptance cannot be claimed as complete.

On activation, verify:

- Device hardware fingerprint;
- Licence key and `license.ini`;
- Licence validity period;
- Model directory;
- System time;
- x64 runtime DLL dependencies;
- Licence state after hardware changes.

## 5. Relationship to the dual-backend architecture

The Baidu SDK is integrated as a vendor backend for the face modality:

- `model`: use the existing local model;
- `sdk`: use the Baidu offline SDK;
- `fusion`: score from both and fuse;
- `auto`: prefer the SDK when available, otherwise fall back per configuration.

Feature vectors from different sources cannot be compared across backends. SDK templates must be compared through the Baidu SDK, and the fusion layer only fuses the scores each returns.

## 6. Remaining acceptance

After licensing completes, perform:

1. Real-device offline initialisation and licence validity checks;
2. On-site face detection, feature extraction, 1:1 and 1:N tests;
3. RGB liveness and PAD attack tests with photos, screens and masks;
4. FAR, FRR, EER measurement and threshold calibration;
5. A/B comparison against the local model and fusion policy validation;
6. Plugin disabling, rollback, uninstall and audit verification;
7. Review of separate consent, PIA and the administrator confirmation flow.
