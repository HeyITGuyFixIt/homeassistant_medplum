# =============================================================================
# FILE: custom_components/medplum/README.md (repo root)
# =============================================================================
# Medplum for Home Assistant

Custom Home Assistant integration for a self-hosted [Medplum](https://www.medplum.com/)
FHIR R4 server. Tracks family health data — built around recurring-fever
surveillance for young children — with Medplum as the durable source of truth.

## Features

- **Opt-in patient discovery** — connect only the patients you choose
- **Per-patient medication assignment** from a two-layer catalog
  (component defaults + your custom entries; RxNorm-coded)
- **Write path**: `medplum.log_temperature`, `medplum.log_medication`
  services with **live 24 h-dose-cap and minimum-spacing guardrails**
  (refusals are explicit service errors; `force: true` overrides)
- **Read path** (poll, default 5 min):
  - temperature (long-term statistics/graphs via `state_class: measurement`)
  - fever binary sensor (threshold configurable, default 38.0 °C)
  - max-24 h temperature
  - per-med dose counter (24 h) and hours-since-last-dose
  - **fever-episode ledger** (diagnostic sensor attributes): start, end,
    peak, duration, doses per med, minutes-to-drop after each dose
- Patient → HA user linkage for per-user dashboards (presentation only —
  see Security below)
- Multiple config entries supported (one per Medplum project credential)

## Setup

1. In Medplum, create a **ClientApplication** (Project Admin page) and copy
   its ID and secret.
2. Settings → Devices & services → Add integration → **Medplum**.
3. Enter base URL + credentials (validated live), select patients, assign
   medications per patient.

## Security model (read this)

The integration holds **one** project-wide client credential. Patient→user
linkage filters **presentation** (dashboards) only; it is NOT an access
boundary. Any HA admin can invoke the services for any connected patient.
True compartmentalization lives in Medplum: separate projects with
restricted AccessPolicies per ClientApplication, one config entry each.

## Known limitations (0.1.0)

- Poll-only (no Medplum Bot/webhook push yet)
- Medication catalog additions via options flow; per-assignment dose/limit
  overrides are stored but editable only by editing the config entry data
- Bundle import not included (use the companion YAML package / raw FHIR)
- One patient's poll failure fails the whole cycle (retry ladder applies)

## License / attribution

RxNorm codes: U.S. National Library of Medicine. Verify any code you add at
https://mor.nlm.nih.gov/RxNav/ — do not trust unverified RxCUIs.
