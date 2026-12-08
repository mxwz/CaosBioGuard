# Raw Capture Samples and Template Versioning

This document describes encrypted storage, version cursors, overwrite history and rollback for raw capture samples of face, fingerprint, iris, palm print, vein, voiceprint, gait, retina and signature.

[**简体中文**](capture-versioning.md) | [**English**](capture-versioning_en.md)

## 1. Design principles

The system stores two kinds of data at once:

1. **Raw capture samples**: face images, fingerprint images, iris images, audio, video or signature trajectories.
2. **Extracted biometric features**: templates produced by models or vendor SDKs, used for recognition and comparison.

Default security policy:

- Raw samples and templates are both encrypted before being written to disk.
- What users and administrators see is an understandable enrolment image, audio clip or video.
- The recognition path uses extracted templates and never depends on the original image directly.
- When the encryption key is missing, writes are refused; silent plaintext storage is not allowed.
- Re-enrolment overwrites the active version, but keeps the previous one for auditing and rollback.

## 2. Version cursors

Each combination of subject, modality and device has two version numbers:

- `0`: previous version
- `1`: currently active version, active by default

### First enrolment

Only version 1 exists after the first enrolment:

| Version | State | Content |
|---|---|---|
| 0 | absent | empty |
| 1 | active | this enrolment's raw sample and features |

### Second enrolment

After enrolling again:

| Version | State | Content |
|---|---|---|
| 0 | archived | the previous raw sample and features |
| 1 | active | this enrolment's raw sample and features |

### Rollback

A rollback does not delete version 1, it only switches the active cursor:

| Version | Before rollback | After rollback |
|---|---|---|
| 0 | archived | active |
| 1 | active | archived |

### Re-enrolling after a rollback

If version 0 is currently active, re-enrolling means:

- The currently active version 0 becomes the new previous version;
- The new enrolment becomes version 1;
- The previously archived version 1 is overwritten and cleaned up;
- Only the two most recent versions are ever kept.

## 3. Data structure

Core implementation:

- `biometrics/capture_store.py`
- `biometrics/capture_store.CaptureRepository`
- `biometrics/capture_store.CaptureVersion`

Each version record contains:

| Field | Description |
|---|---|
| `subject` | Subject identifier |
| `modality` | Biometric modality |
| `device_id` | Source device or enrolment client |
| `version` | 0 or 1 |
| `is_active` | Whether this is the active cursor |
| `image` | Encrypted raw sample |
| `image_mime` | Raw sample MIME type |
| `template` | Encrypted feature template |
| `quality` | Capture quality score |
| `digest` | Template integrity digest |
| `meta` | Non-sensitive auxiliary information |
| `created_at/updated_at` | Creation and update timestamps |

## 4. API

The multi-modal web API already exposes capture version endpoints.

### Query versions

```http
GET /api/biometrics/captures/versions?subject=Zhang%20San&modality=fingerprint&device_id=WEB
```

### View a raw sample

```http
GET /api/biometrics/captures/image?subject=Zhang%20San&modality=fingerprint&device_id=WEB
```

Pass `version=0` or `version=1` to view a specific version; without it, the currently active version is returned.

### Roll back a version

```http
POST /api/biometrics/captures/rollback
Content-Type: application/json
Authorization: Bearer <token>

{
  "subject": "Zhang San",
  "modality": "fingerprint",
  "device_id": "WEB"
}
```

## 5. Local versus cloud storage

Raw biometric samples are sensitive personal information. Uploading them permanently to the cloud raises compliance, leakage and unauthorised-access risk, so the recommended shape is "edge encrypted primary storage + optional cloud metadata/backup".

### Default recommendation: local encrypted primary storage

- Raw samples and templates stay on the edge or a local server.
- Data is encrypted with Fernet.
- While the admin console is online, enrolment images are read from the edge through authenticated APIs.
- The cloud keeps only device status, record digests, template digests or backup indexes by default.

### Optional: encrypted cloud backup

Enable cloud backup of raw samples only after separate consent, privacy policy, PIA, access control and backup policy are in place.

Requirements:

- HTTPS in transit;
- Server-side encryption at rest;
- Tiered administrative permissions;
- Logged access;
- Support for de-registration sealing and on-demand retrieval;
- Explicit data location and retention period.

## 6. Permanent retention and de-registration sealing

The system can be designed for permanent retention, but "permanent" must distinguish normal state from de-registered state.

### Normal state

Users can view their own information; administrators can view people within their authorised scope.

### De-registration, resignation, lease termination

After an account is de-registered, raw samples and templates move into the de-registered data zone:

- No longer shown in normal user lists;
- Sealed with encryption;
- Necessary audit records retained;
- Retrieved only through an authorised process;
- Retention period governed by applicable laws, industry rules and organisational policy.

## 7. Compliance prerequisites

Before enabling raw sample retention, complete:

- Privacy policy and processing-rule disclosure;
- Separate consent for biometric information;
- Personal information protection impact assessment (PIA);
- Isolation between administrator and ordinary-user permissions;
- Encryption, backup, rollback, de-registration sealing and audit mechanisms;
- Acceptance testing with real devices and real personnel data.
