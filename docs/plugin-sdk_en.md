# Pluggable SDK Plugin Protocol

This document describes CaosBioGuard's vendor SDK plugins, standard template packages, signature verification and registry. Plugin directories are not committed to the repository by default; sample plugins live in `plugins/available/` and runtime installations in `plugins/installed/`.

[**简体中文**](plugin-sdk.md) | [**English**](plugin-sdk_en.md)

## 1. Two kinds of importable object

### 1.1 Standard template package

A standard template package uses `template.toml` and imports a `BioTemplate` that the system already defines. Arrays may be supplied as external `.npy` files or base64.

Import flow:

1. Safe ZIP extraction;
2. Validate `template.toml` and the arrays;
3. Build the `BioTemplate`;
4. Write into the encrypted template store;
5. If raw samples are included, write them into the encrypted sample version store as well.

Importing a standard template is not the same as automatically supporting a vendor's private template. Private `.bin`, `.dat` or vendor features must be interpreted by the matching adapter.

### 1.2 Native SDK plugin

A native SDK plugin uses `plugin.toml` and provides an adapter entry point. The adapter must inherit `VendorAdapter`, implement availability checks and feature extraction, and implement comparison, liveness or user management according to its capabilities.

Python cannot call C++ class member functions directly. C/C++ SDKs must first expose a stable C ABI, which Python then loads through `ctypes`.

## 2. Manifest fields

Core `plugin.toml` fields:

- `schema_version`: currently `1.0`;
- `plugin_id`, `name`, `version`, `vendor`;
- `modalities`: at least one modality;
- `platforms`: e.g. `windows-x64`, `linux-x64`, `linux-arm64`;
- `adapter_class`: module and class name inside the plugin;
- `capabilities`: detection, extraction, comparison, liveness, user management and so on;
- `permissions`: camera, microphone, serial port, model directory and so on;
- `native_libraries`: relative paths of native libraries inside the plugin;
- `license_path`, `model_path`;
- `min_app_version`, `enabled_by_default`.

Platforms, capabilities and permissions are all allowlisted. Unknown field combinations, empty modalities, wrong protocol version or illegal adapter paths are rejected.

## 3. Integrity and security

The plugin package is hashed recursively: SHA256 over every file except `signature.sig`, forming a canonical hash that is then verified with an Ed25519 public key.

Default policy:

- Unsigned plugins are refused installation;
- Only development testing may bypass with `CAOS_ALLOW_UNSIGNED_PLUGINS=true` or `allow_unsigned=True`;
- Native library, licence and model paths must not be absolute, contain `..`, or be symlinks;
- ZIP extraction enforces zip-slip and path traversal checks;
- Plugins are registered only after being copied into a controlled directory;
- Enabling actually loads the adapter and runs `check_available()`; on failure the plugin stays disabled.

## 4. Registry

`PluginManager` keeps the registry and audit tables in SQLite and supports:

- Install and replace;
- List and detail queries;
- Enable and disable;
- Health checks;
- Dynamic adapter loading;
- Audit records.

The web admin API provides routes for listing, installing, enabling, disabling, health checking and importing standard templates.

## 5. Baidu face example

The sample plugin lives at:

```text
plugins/available/baidu_face/
├── plugin.toml
└── adapter.py
```

The Windows C ABI wrapper lives at:

```text
vendor_wrappers/baidu_face/
├── caos_bdface.h
├── caos_bdface.cpp
├── CMakeLists.txt
└── build.ps1
```

The wrapper currently builds `caos_bdface.dll`, which `BaiduFaceSDKAdapter` loads on the Python side. Because the Baidu licence has not been activated on this device yet, real-device offline recognition, liveness and accuracy still require post-licensing acceptance.

## 6. Go-live boundaries

Before any real vendor SDK goes live, at least complete:

1. Device fingerprint and licence activation;
2. Native library runtime dependency checks;
3. Administrator confirmation and audit;
4. Separate consent and a personal information protection impact assessment;
5. Real-device FAR, FRR, EER and PAD attack testing;
6. Cross-checking model and SDK templates of the same origin;
7. Drills for disabling, rolling back and uninstalling the plugin.
