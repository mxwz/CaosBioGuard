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
| POST | `/enroll` | Enrol a template (supports atomic per-channel signature bundles) |
| POST | `/verify` | 1:N verification (signature matches include style comparison notes) |
| POST | `/signature/calibrate` | Per-channel signature calibration check (no database write) |
| POST | `/signature/style-check` | Authenticated signature style check with reference stroke overlay |

For the face modality, `/api/biometrics/enroll|verify` returns `409`; keep using `/faces` and `/api/face_compare` so the same face is not written twice.

## Sample formats

`POST /enroll` and `/verify` accept two request shapes:

### multipart/form-data

| Field | Applies to |
|---|---|
| `subject` | Required for enrolment |
| `modality` | `voiceprint/fingerprint/iris/palmprint/vein/gait/retina/signature` |
| `file` | Image (all but voiceprint/gait), WAV, gait video, signature image, or signature calibration JSON (`.json`) |
| `strokes` | Signature trajectory JSON string, e.g. `[[[x,y,t],...]]` or a list of point dicts carrying `input_type` |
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

Voiceprint uses `audio_base64` (WAV); gait uses a `frames_base64` list or a `file` video. Signature supports three shapes: ① `strokes` (points with optional `t`, `stroke`, `input_type`, `pressure`) plus optional `image_base64`; ② `image_base64` or an uploaded image `file` alone (static ink features); ③ a per-channel calibration bundle:

```json
{
  "modality": "signature",
  "subject": "Zhang San",
  "payload": {
    "version": 1,
    "policy": "smart",
    "channels": {
      "mouse": [
        {"strokes": [{"x": 10, "y": 20, "t": 0, "stroke": 0, "input_type": "mouse"}], "input_type": "mouse", "t_unit": "s"}
      ],
      "touch": ["...touch channel samples..."]
    }
  }
}
```

Per-channel rules: each sample's canonical channel (`mouse` / `touch` / `pen`) must match its `channels` key; otherwise the whole bundle is rejected with HTTP `400` before any write. Each channel keeps at most 3 exemplars. Bundles are validated in full before writing, so a failed submission never deletes the subject's previously enrolled signature templates. Enrolment stores higher-quality exemplars preferentially; if an existing higher-quality template blocks the save, `data.ok` is `false` with an explanatory issue. On success `data.detail.channels` reports per-channel counts, pressure availability, and pairwise consistency.

## Signature calibration `POST /signature/calibrate`

Request body:

```json
{
  "channel": "mouse",
  "policy": "smart",
  "existing": ["up to 3 previously collected sample payloads"],
  "candidate": "new sample payload"
}
```

- Samples failing the quality gate or channel consistency check return HTTP `200` with `candidate_ok=false` and `issues` explaining why (nothing is written to the store).
- `channel_summary` contains `count`, `can_finish`, `recommended_more`, `min_pairwise`, and Chinese `message`/`tips`:
  - `smart`: with 1 sample of quality ≥ `signature_single_quality`, `can_finish=true` (explicitly warning that cross-session variation is not yet measured); with 2 samples `can_finish=true`, and when `min_pairwise >= signature_stable_score` `recommended_more=false` (third sample waived); with ≥3 samples finishing is always allowed.
  - `strict`: `can_finish=true` only when there are at least 3 samples and `min_pairwise` meets the floor (`max(0.45, signature_stable_score - 0.20)`).
- `limits` echoes `max_per_channel`, `stable_score`, and `single_quality`.

## Signature style check `POST /signature/style-check`

Request body `{"subject": "Zhang San", "sample": <signature sample payload>}`. Permissions: admins (session `user == 'admin'` or a pure bearer token caller) may check any subject; other logged-in sessions may only check themselves (defaulting `subject` to the logged-in user) and receive `403` otherwise. An unenrolled `subject` returns `404`.

The response fields are returned at the **top level** (not inside `data`): `passed`, `score`, `threshold`, `quality`, `comparison` (`static_score` / `traj_score` / `rhythm_score` / `matched_channel` / `cross_channel` / `feedback`), `feedback`, `reference` (`{channel, traces}`, per-stroke polylines normalised into `[0,1]` preserving the reference aspect ratio for overlay drawing), and `disclaimer`.

`/verify` responses for matched signatures also include `comparison`, `style_feedback`, `matched_channel`, and `cross_channel` under `data.match.details`. Cross-input-method matches are flagged with `comparison.cross_channel` and a hint to enrol a template for that input method.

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
