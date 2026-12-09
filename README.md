# Medplum for Home Assistant

Track your household's medical data — temperatures, medication doses, fever
episodes — in a self-hosted [Medplum](https://medplum.com) FHIR server, and
surface it as native Home Assistant entities. Medplum is the source of
truth: HA entities are derived state that rebuilds from the server.

## Features

- **Opt-in patient discovery** — connect only the family members you choose;
  server data is never modified by connecting or disconnecting.
- **Coded FHIR records** — temperatures are `Observation` (LOINC 8310-5),
  doses are `MedicationAdministration` (RxNorm-coded). Exportable,
  portable, usable by any FHIR consumer.
- **Per-patient medication assignment** with 24h dose caps and minimum
  spacing guardrails (overridable per call with `force`).
- **Tap-to-log dose buttons** — one per patient × assigned medication.
- **Read-back entities**: latest temperature (long-term statistics via
  `state_class: measurement`), fever binary sensor, dose counters,
  hours-since-dose, and a **fever episode ledger** — episodes are maximal
  runs of fever readings; antipyretic-masked dips don't falsely close one.
- **Configurable display unit** (system default / °C / °F) with canonical
  Celsius storage; explicit unit per service call so data is never
  ambiguous.

## Requirements

- A Medplum server (self-hosted or Medplum cloud) and a dedicated
  `ClientApplication` with its ID + secret.
- Home Assistant 2025.1 or newer.

## Setup

1. In Medplum, create a **dedicated client** (Project → Admin → Clients)
   for Home Assistant. Copy the secret at creation time — it is shown once.
2. *(Recommended)* Attach an `AccessPolicy` to the client's project
   membership, allowing `Patient` (read-only), `Observation`, and
   `MedicationAdministration`.
3. Install this integration (HACS custom repository or the Marketplace).
4. Add the integration, enter the **API server URL** — not the web app
   (see Troubleshooting) — plus the client ID and secret.
5. Select the patients to connect and assign their medications.

## Usage

- **Log a temperature**: the `medplum.log_temperature` action, or wire a
  dashboard button to it. Value + explicit unit; canonical °C is stored.
- **Log a dose**: press the patient's `button.<name>_log_<medication>`, or
  call `medplum.log_medication` (accepts `effective_datetime` for
  backfills and `force` to override a guardrail refusal).
- **Backfilling history**: enter doses/temperatures **chronologically** —
  guardrails evaluate each dose against the window ending at its own
  timestamp, so a legal-at-the-time schedule backfills cleanly.
- **Export for a doctor visit**: the episode ledger sensor's
  `recent_episodes` attribute plus HA's temperature statistics/History
  cards cover the usual visit summary.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Token request failed (HTTP 405)` from nginx | `base_url` points at the Medplum **web app**, not the **API server**. Use the API host/port (commonly `:8103`, not the app's `:8104`). |
| `Authentication failed` with fresh credentials | Secret was copied after the once-only reveal (masked value), the client is in a different project, or Cloudflare Access/Zero Trust is intercepting `/oauth2/token` — bypass that path for the integration. |
| `Unknown search parameter: date` | Some Medplum builds don't index `date` on MedicationAdministration. This integration filters dates client-side; don't re-add the parameter without checking. |
| Temperature statistics restart | Switching the display unit starts a fresh long-term statistics series. Pick a unit once and keep it. |
| Empty user dropdown in "Edit patient" | HA version lacks the user-listing API the flow tries first; linking is optional and the flow degrades gracefully. |

## Security notes

- Linking patients to HA users is **presentation-level filtering, not a
  security boundary**. Anyone with HA access to the integration's actions
  can log for any connected patient. For real compartmentalization, use
  separate Medplum projects with separate ClientApplications (one HA config
  entry per project) and AccessPolicies.
- Store credentials only in the config entry; never in YAML or scripts.

## Medication codes

Medication catalog entries require a **verified** RxCUI. Look it up at
[RxNav](https://mor.nlm.nih.gov/RxNav) — the NDC printed on the bottle
resolves it in one query (`rxnav.nlm.nih.gov/REST/rxcui.json?idtype=NDC&id=...`).
RxNorm normalizes concentrations (100 mg/5 mL → 20 mg/mL), so search by the
normalized form if the bottle text finds nothing. Never guess a code: a
wrong-but-plausible RxCUI poisons the record silently.

## Status

1.0.0 — in active development by a sole maintainer with Lumo AI assistance (issues welcome, PRs
reviewed as time allows). Roadmap: NDC-assisted medication lookup, dose
inventory devices, Medplum Bot push. Not affiliated with Medplum.
