# Multi-Biometric API (`/api/biometrics`)

Authentication: an administrator session, or the header `Authorization: Bearer <[WebAdmin] token>` (`X-Auth-Token` is also accepted).

[**简体中文**](biometrics-api.md) | [**English**](biometrics-api_en.md)

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/health` | Number of available engines, template statistics, version |
| GET | `/modalities` | Specs, thresholds and dependency availability for the 9 modalities |
| GET | `/subjects` | Enrolled subjects and their modalities |
| GET | `/stats` | Template count and average quality per modality |
| DELETE | `/subjects/<subject>` | Delete all templates for that subject |
| POST | `/quality` | Quality assessment only, no database write |
| POST | `/enroll` | Enrol a template |
| POST | `/verify` | 1:N verification |

For the face modality, `/api/biometrics/enroll|verify` returns `409`; keep using `/faces` and `/api/face_compare` so the same face is not written twice.

## Sample formats

`POST /enroll` and `/verify` accept two request shapes:

### multipart/form-data

| Field | Applies to |
|---|---|
| `subject` | Required for enrolment |
| `modality` | `voiceprint/fingerprint/iris/palmprint/vein/gait/retina/signature` |
| `file` | Image (all but voiceprint/gait/signature), WAV, gait video |
| `strokes` | Signature trajectory JSON string, e.g. `[[[x,y,t],...]]` |
| `device_id` | Optional, defaults to `WEB` |

### application/json

```json
{
  "subject": "Zhang San",
  "modality": "iris",
  "image_base64": "data:image/png;base64,...",
  "device_id": "edge-001"
}
```

Voiceprint uses `audio_base64` (WAV); gait uses a `frames_base64` list or a `file` video;
signature uses the `strokes` array, with an optional `image_base64` signature image.

## Responses

```json
{"status": "ok", "data": {"ok": true, "quality": 0.86, "samples": 1, "template_bytes": 4211}}
```

`/verify`:

```json
{"status":"ok","data":{"passed":true,"match":{"subject":"Zhang San","score":0.91,"threshold":0.6,"quality":0.88,"margin":0.12,"details":{}}}}
```

## Mobile

The aggregated mobile API lives under `/api/mobile`: `login`, `overview`, `records`, `devices`, `profile`, `enroll-request`, `enroll-requests`. Employees use `X-Mobile-Subject` to view their own data; administrators use the same bearer token.
