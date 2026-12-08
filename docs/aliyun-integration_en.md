# Integrating the Four Alibaba Cloud Face Product Lines

[**简体中文**](aliyun-integration.md) | [**English**](aliyun-integration_en.md)

## 1. Scope

This batch reserves four routes, but they belong to different products and billing chains and cannot be merged into a single SDK:

| Route | Module/API | Runs on | Current capability |
|---|---|---|---|
| VIAPI Facebody | `alibabacloud_facebody20191230`, `CompareFace` | Server | Cloud-side 1:1 face comparison |
| IMM | `alibabacloud_imm20200930`, `CompareImageFaces` | Server + OSS | Face similarity by OSS URI |
| CloudAuth | `alibabacloud_cloudauth20190307` | Server | Financial-grade real-person verification, liveness, verification ticket flow |
| Android AAR | Alibaba Cloud real-person verification Android SDK | Phone native layer | On-device capture, MetaInfo, liveness and verification |

Without credentials, `mock=true` exercises the minimal chain "availability → quality → reference templates → same-image/different-image scores → liveness" without calling Alibaba Cloud at all.

## 2. Optional dependencies

Install before real calls:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements/requirements-cloud-vendors.txt
```

Default installation and basic tests do not depend on these packages.

## 3. Configuration

### Facebody

```ini
[VendorSDK.face]
enabled=true
vendor=aliyun
route=facebody
mock=false
region_id=cn-shanghai
access_key_id=${ALIBABA_CLOUD_ACCESS_KEY_ID}
access_key_secret=${ALIBABA_CLOUD_ACCESS_KEY_SECRET}
```

`CompareFace` accepts image URLs, and local files can also be passed as base64.

### IMM

```ini
[VendorSDK.face]
enabled=true
vendor=aliyun
route=imm
mock=false
region_id=cn-beijing
project_name=your-project
```

IMM 2020-09-30 `CompareImageFaces` requires two OSS URIs in the same region, for example:

```text
oss://your-bucket/face-a.jpg
oss://your-bucket/face-b.jpg
```

Local images must be uploaded to OSS first; a local path cannot be passed to IMM directly.

### CloudAuth

```ini
[VendorSDK.face]
enabled=true
vendor=aliyun
route=cloudauth
mock=false
region_id=cn-shanghai
scene_id=your-scene-id
product_code=ID_MIN
model=NO_LIVENESS
cert_type=IDENTITY_CARD
cert_name=Full Name
cert_no=ID number
```

A complete H5/native verification also needs `InitFaceVerify`, `DescribeFaceVerify`, callbacks, a return URL and scene configuration.

### Android AAR

```ini
[VendorSDK.face]
enabled=true
vendor=aliyun
route=android_aar
mock=false
native_bridge_ready=true
aar_dir=mobile/capacitor/android/app/libs
```

Python cannot load an AAR directly. A real flow requires a new native plugin in the Capacitor Android project that:

1. Delays `ZIMFacade.install(context)` until the user accepts the privacy policy;
2. Calls `getMetaInfos` to obtain device environment information;
3. Calls the server's `InitFaceVerify` to exchange for a `CertifyId` and `CertifyUrl`;
4. Triggers verification on the phone;
5. Obtains the result on the server through a callback or `DescribeFaceVerify`.

## 4. Credential-free verification

### Python unit tests

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_aliyun_adapter.py
```

### Web API mock

After logging in as administrator:

```http
GET /api/biometrics/cloud-vendors/catalog
POST /api/biometrics/cloud-vendors/aliyun/mock
```

The POST body may be:

```json
{"route": "facebody"}
```

`route` may be `facebody`, `imm`, `cloudauth` or `android_aar`. The endpoint returns quality, two reference templates, same-image and different-image scores, and the mock liveness result.

## 5. Credentials and compliance boundaries

1. Credentials may only live in server-side environment variables or external secure configuration; never in Git, front-end JavaScript or an APK.
2. Use a least-privilege RAM sub-account authorised per route rather than the primary account AK.
3. Public services must use HTTPS, strong tokens and callback signature validation.
4. Financial-grade real-person verification involves ID documents, faces, liveness and risk-control data, so going live requires a completed PIA, separate consent, retention-period and de-registration policy review.
5. The current mock results only prove the engineering chain runs; they say nothing about real FAR, FRR, liveness pass rates or risk-control effectiveness.

## 6. Official references

- Facebody CompareFace: https://next.api.aliyun.com/document/facebody/2019-12-30/CompareFace
- Facebody Python SDK: https://next.api.aliyun.com/api-tools/sdk/facebody?version=2019-12-30&language=python-tea
- IMM face similarity comparison: https://help.aliyun.com/zh/imm/user-guide/face-similarity-comparison
- CloudAuth Python examples: https://help.aliyun.com/zh/id-verification/financial-grade-id-verification/call-examples-of-sdk-for-python-2
- Android SDK integration: https://help.aliyun.com/zh/id-verification/financial-grade-id-verification/integrate-sdk-for-android-into-an-android-application-2
