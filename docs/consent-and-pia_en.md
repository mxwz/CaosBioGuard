# Separate Consent, PIA and Regulatory Filing Trail

This document explains separate consent, privacy policy, personal information protection impact assessment (PIA), de-registration sealing and an optional blockchain/notarisation filing flow for biometric processing. It is an engineering and management design; before going live it must still be reviewed by the organisation's legal or compliance staff against the real scenario.

[**简体中文**](consent-and-pia.md) | [**English**](consent-and-pia_en.md)

## 1. Why separate consent is required

Biometric information is sensitive personal information. Article 28 of the Personal Information Protection Law of the People's Republic of China lists biometric information as sensitive personal information; Article 29 requires separate consent to process sensitive personal information. Article 55 additionally requires a personal information protection impact assessment and a record of processing before processing sensitive personal information.

Reference:

- Personal Information Protection Law of the PRC (npc.gov.cn):
  http://www.npc.gov.cn/npc/c2/c30834/202108/t20210820_313088.html

## 2. Separate consent is not a long agreement

Separate consent is not one sentence buried in a lengthy user agreement, and not a pre-ticked box. In the specific scenario it should make clear to the user:

- Which biometric trait is collected;
- Why it must be collected;
- Whether a model or a vendor SDK is used;
- Where raw samples and templates are stored;
- Whether anything goes to the cloud and whether it is backed up;
- How long it is kept;
- What administrators and users can each see;
- What impact this has on the individual's rights;
- How to query, roll back, withdraw, de-register or seal the data.

## 3. Recommended separate-consent interaction

A combination of "confirmation page/dialog + standalone agreement + explicit button" works well.

### Recommended flow

1. The user enters the enrolment flow.
2. The system shows a biometric notice page.
3. The user can read the full privacy policy and the SDK description.
4. Independent checkboxes are shown for the current modality, for example:
   - "I have read and agree to the collection of face information for attendance and access control"
   - "I have read and agree to the collection of fingerprint information for identity verification"
5. While unchecked, the confirm button is disabled.
6. The user clicks "Agree and start enrolment".
7. The system records the consent version, time, device, subject and agreement hash.
8. Consent is obtained again if the purpose, modality or storage location later changes.

### Multi-modal handling

Consent should be given per modality rather than one checkbox covering every biometric:

- Face as its own item;
- Fingerprint as its own item;
- Iris as its own item;
- Voiceprint as its own item.

This supports tiered hardware and complies with the data-minimisation principle.

## 4. PIA content

A personal information protection impact assessment should at least cover:

1. Whether the purpose and method of processing are lawful, legitimate and necessary.
2. Whether the scenario genuinely needs that biometric trait.
3. The collection, storage, use, backup and deletion flow for raw samples and templates.
4. Data flows involving models, vendor SDKs and third-party services.
5. Impact on individual rights and security risks.
6. Encryption, access control, log auditing, masking and backup measures.
7. Risk differences across offline, online, LAN, public network, integrated and separated modes.
8. Data sealing and on-demand retrieval after resignation, lease termination or de-registration.
9. Incident response plans and notification mechanisms.

Under Article 56 of the Personal Information Protection Law, the assessment covers the lawfulness, legitimacy and necessity of purpose and method, the impact on personal rights and security risks, and whether protective measures are lawful, effective and proportionate to the risk; the assessment report and processing records must be kept for at least three years.

## 5. Consent record fields

Store consent records locally or server-side, and never store unnecessary sensitive plaintext.

| Field | Description |
|---|---|
| `subject` | Subject identifier |
| `modality` | Corresponding modality |
| `consent_version` | Agreement version |
| `consent_hash` | Agreement text hash |
| `policy` | Granted / refused / withdrawn |
| `device_id` | Enrolment device |
| `created_at` | Consent time |
| `updated_at` | State change time |
| `storage_location` | Local / cloud / hybrid storage |
| `source_ip` | Optional, for auditing |
| `record_hash` | Integrity hash of this record |

## 6. Withdrawing consent and de-registration sealing

Users should be able to check their own authorisation state and withdraw consent according to the rules. Note:

- Withdrawal does not affect the validity of processing that already happened.
- If attendance, access control, labour management or legal obligations still require the data, the basis and the sealing method must be explained.
- After resignation, lease termination or de-registration, the person is no longer shown in normal user lists.
- Data moves into the de-registered data zone, retaining only storage, encryption and authorised on-demand retrieval.
- The exact retention period depends on laws, industry rules and organisational policy.

## 7. Blockchain and notarisation filing

Blockchain can strengthen the evidence chain, but cannot replace lawful notice and consent, and raw biometric samples should not be put on chain.

### Recommended for on-chain recording

- Agreement version hashes
- Consent record hashes
- Template version digests
- Enrolment time and device identifier
- Hashes of rollback, de-registration and sealing operations

### Not recommended for on-chain recording

- Raw face, fingerprint or iris images
- Full templates that can restore a person's identity
- Phone numbers, addresses, ID numbers and similar sensitive fields
- Unencrypted access logs

The role of a blockchain or notarisation service is to prove that "a given agreement or record existed at a given time and has not been tampered with"; the raw data must still live in encrypted, controlled local or cloud storage.

## 8. Engineering interfaces already available

The core implementation is in `biometrics/consent.py`, providing `ConsentRepository` and `ConsentRecord` with grant, withdraw, latest-state query and history query. The web API already provides:

- `GET /api/biometrics/consent/latest`
- `GET /api/biometrics/consent/list`
- `POST /api/biometrics/consent/grant`
- `POST /api/biometrics/consent/withdraw`

This store keeps only agreement version, agreement hash, state and audit fields — never raw biometric samples or full templates. Once the enrolment UI is wired up, it should verify a valid `granted` record for the modality before writing to `CaptureRepository`.

## 9. Engineering checklist

Suggested additions in later implementation:

- A pre-enrolment consent page with independent checkboxes;
- A consent record table and state transitions;
- Agreement version numbers and hashes;
- A PIA template and an assessment-report directory;
- Withdrawal, de-registration, sealing and on-demand retrieval flows;
- An optional blockchain attestation adapter;
- An admin audit page;
- Integration with the `CaptureRepository` version cursor.
