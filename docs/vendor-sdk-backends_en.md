# Model Recognition and Vendor SDK Dual Backends

[**简体中文**](vendor-sdk-backends.md) | [**English**](vendor-sdk-backends_en.md)

## 1. Why it is not either/or

Biometric systems usually have two kinds of backend at once:

| Backend | Input | Output | Advantages | Main cost |
|---|---|---|---|---|
| Local model/algorithm | Raw image, audio, video, trajectory | Standard `BioTemplate` | Vendor-neutral, works offline, uniform data format, easy to fuse | Real accuracy depends on the model, training data and on-site tuning |
| Vendor SDK | Sensor raw data or vendor templates | Vendor template, scores, liveness result | Deeply matched to the capture hardware, usually including device drivers, quality control, anti-spoofing and licensing | Platform lock-in, private protocols, licences and deployment dependencies |

So modalities such as fingerprint, iris, palm print, vein and retina **should support both model recognition and vendor SDKs**. The local engines in this repository provide the uniform offline algorithm path; vendor SDKs are integrated through an adapter layer so private protocols never leak into the UI, the business service or the storage layer.

## 2. Software structure

```text
BiometricService
        │
        ▼
HybridEngine
 ├── Model Engine: local model/algorithm, outputs standard BioTemplate
 └── VendorAdapter: wraps a vendor Python SDK or an external command
        │
        ▼
BioTemplateStore: model / sdk templates stored separately and able to coexist
```

Related modules:

| Module | Responsibility |
|---|---|
| `biometrics/adapters/base.py` | Vendor adapter abstraction |
| `biometrics/adapters/generic.py` | Generic Python/command-line SDK adapter and template normalisation |
| `biometrics/adapters/registry.py` | Registers SDKs by modality and reads policy configuration |
| `biometrics/adapters/hybrid.py` | Hybrid model + SDK engine |
| `biometrics/store.py` | Stores templates side by side keyed by the `backend` field |

## 3. Backend policies

Configuration entry:

```ini
[BiometricBackends]
default_policy=auto
allow_fallback=true
```

| Policy | Behaviour |
|---|---|
| `auto` | Use the vendor SDK when available, fall back to the local model when not |
| `model` | Force the local model, never call the vendor SDK |
| `sdk` | Force the vendor SDK; with `allow_fallback=false` an unavailable SDK is a failure |
| `fusion` | Run both model and SDK and fuse the scores by weight, for high-security scenarios |

Policies can also be overridden per modality:

```ini
[VendorSDK.fingerprint]
enabled=true
policy=fusion
```

A single request can also select a backend temporarily via `BioSample.meta['backend']='model'`.

## 4. Vendor SDK configuration

### 4.1 Python SDK mode

```ini
[VendorSDK.fingerprint]
enabled=true
vendor=example
mode=python
python_class=vendor_adapters.FingerprintAdapter
template_format=iso19794-2
sdk_version=1.0
```

The wrapper class referenced by `python_class` should implement:

- `caos_available()`: check drivers, licensing and device connection;
- `caos_extract(sample)`: return a `BioTemplate`, bytes, base64, vector or dict;
- `caos_compare(probe, gallery)`: return a 0–1 score;
- `caos_liveness(sample)`: return a `LivenessReport`;
- `caos_quality(sample)`: return a `QualityReport`.

The wrapper's purpose is to convert vendor-private structures into the system's uniform types, so the business layer never imports a vendor SDK directly.

### 4.2 External command mode

Suited to C/C++, Java or SDKs that can only run standalone:

```ini
[VendorSDK.fingerprint]
enabled=true
mode=command
command=C:/sdk/caos_sdk_wrapper.exe
args=--device finger-01
timeout=8
```

The program exchanges JSON on stdin/stdout, and the system invokes it with `subprocess.run(..., shell=False)` — no shell. The command wrapper must handle device paths, timeouts, error codes and template encoding explicitly.

## 5. Template coexistence

The template store distinguishes entries with a `backend` field:

- `model`: local model templates;
- `sdk`: vendor templates;
- more backends can be added later.

The same subject and modality can hold both templates at once:

```text
subject=Zhang San, modality=fingerprint, backend=model
subject=Zhang San, modality=fingerprint, backend=sdk
```

When both exist, default 1:N search prefers the SDK template; specifying `backend=model` searches model templates only. Fusion verification reads both and merges the results.

## 6. Acceptance requirements for real devices

Even with both model and SDK integrated, synthetic samples alone cannot prove production readiness:

1. Confirm device drivers, baud rate/USB/network, licence files and runtime platform;
2. Confirm whether the SDK outputs raw images, standard templates or private templates;
3. Capture real personnel samples and evaluate FAR, FRR, EER, thresholds and stability;
4. Validate the model, the SDK, automatic fallback and the fusion policy separately;
5. Validate network loss, device disconnection, licence expiry, template version upgrades and power-loss recovery;
6. For fingerprint, iris and vein, validate the effects of on-site lighting, dry/wet fingers, glasses, distance and angle.

## 7. Cloud vendor routes

Tencent Cloud IAI, Huawei Cloud FRS and Alibaba Cloud VIAPI/IMM/CloudAuth are primarily cloud APIs, so their Python adapters belong on the server, keeping credentials server-side and out of mobile clients. The Alibaba Cloud Android AAR is an on-device SDK and needs a separate Capacitor native plugin.

For the configuration, mocks and acceptance boundaries of the four Alibaba Cloud routes see `docs/aliyun-integration_en.md`.

## 8. Current boundaries

The code already provides the dual-backend interfaces, a generic adapter, the hybrid engine, template coexistence, placeholders for the four Alibaba Cloud routes and automated tests. Real-device results for specific vendor SDKs still depend on the actual hardware, drivers, licensing and on-site data; until a given SDK is integrated, no specific model can be claimed as accepted.
