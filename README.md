# Medplum for Home Assistant

Track your household's medical data — temperatures, medication doses, fever
episodes — in a self-hosted [Medplum](https://medplum.com) FHIR server, and
surface it as native Home Assistant entities. Medplum is the source of
truth: HA entities are derived state that rebuilds from the server.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=HeyITGuyFixIt&repository=homeassistant_medplum&category=integration)

## Features

- **Opt-in patient discovery** — connect only the family members you choose;
  server data is never modified by connecting or disconnecting.
- **Patient creation from Home Assistant** — add a family member without
  opening the Medplum app. A mandatory duplicate check (name + birth date)
  runs before anything is written. A clean create-and-connect happens in
  one motion; creating despite a duplicate match lands the patient
  disconnected on purpose, so a walked-past warning gets a cooling-off
  period. Assigning medications is always a separate, deliberate step.
- **Coded FHIR records** — temperatures are `Observation` (LOINC 8310-5),
  doses are `MedicationAdministration` (RxNorm-coded). Exportable,
  portable, usable by any FHIR consumer.
- **Per-patient dosing** — each patient gets their own prescribed amount
  per medication; tap-to-log buttons are dose-correct with zero entry.
- **NDC-assisted medication lookup** — enter the NDC printed on the bottle
  (or search by name) and pick from RxNav's verified clinical-drug concepts.
  Never type a code from memory.
- **Per-patient medication assignment** with 24h dose caps and minimum
  spacing guardrails (overridable per call with `force`).
- **Tap-to-log dose buttons** — one per patient × assigned medication, with
  icons that reflect the medication's formulation (liquid, tablet,
  injection...).
- **Fix mistakes without leaving HA** — `medplum.update_resource` amends a
  mistyped temperature or dose using the resource ID from the sensor attributes or the log-time event;
  FHIR versioning keeps the full history on the server. Soft-delete marks
  an incorrect record `entered-in-error` — double-presses, wrong meds, or
  test data; nothing is ever hard-deleted.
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
5. Select the patients to connect and assign their medications and doses.

## Usage

- **Log a temperature**: the `medplum.log_temperature` action, or wire a
  dashboard button to it. Value + explicit unit; canonical °C is stored.
- **Log a dose**: press the patient's `button.<name>_log_<medication>`, or
  call `medplum.log_medication` (accepts `effective_datetime` for
  backfills and `force` to override a guardrail refusal).
- **Backfilling history**: enter doses/temperatures **chronologically** —
  guardrails evaluate each dose against the window ending at its own
  timestamp, so a legal-at-the-time schedule backfills cleanly.
- **Fixing a mistake**: call `medplum.update_resource` with the resource
  ID. Where to find it: the temperature sensor's `observation_id`
  attribute (or `reading_history`), the dose sensor's
  `last_administration_id` (or `dose_history`), or an automation on the
  `medplum_*_logged` events. (The Logbook does not show these - its events
  are entity-bound, and the log-time events fire with no entity context.) Amend corrects the value,
  dose amount, or time; `action: soft_delete` retires an incorrect record.
- **Export for a doctor visit**: the episode ledger sensor's
  `recent_episodes` attribute plus HA's temperature statistics/History
  cards cover the usual visit summary.

## Scheduled vs. PRN medications

The 24h dose cap is a **rolling** window, inclusive at both edges. For PRN
medications (acetaminophen, ibuprofen), set the cap to the prescriber's
daily maximum — that's the guardrail that matters. For **scheduled**
medications (antibiotics), set the cap **one higher than doses per day**
(e.g. 3 for twice-daily) and let minimum spacing do the guarding: a cap
equal to doses/day will refuse a perfectly on-time schedule. If you hit
the cap, the refusal message tells you exactly when the window frees.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Token request failed (HTTP 405)` from nginx | `base_url` points at the Medplum **web app**, not the **API server**. Use the API host/port (commonly `:8103`, not the app's `:8104`). |
| `Authentication failed` with fresh credentials | Secret was copied after the once-only reveal (masked value), the client is in a different project, or Cloudflare Access/Zero Trust is intercepting `/oauth2/token` — bypass that path for the integration. |
| `Unknown search parameter: date` | Some Medplum builds don't index `date` on MedicationAdministration. This integration filters dates client-side; don't re-add the parameter without checking. |
| Temperature statistics restart | Switching the display unit starts a fresh long-term statistics series. Pick a unit once and keep it. |
| Empty user dropdown in "Edit patient" | HA version lacks the user-listing API the flow tries first; linking is optional and the flow degrades gracefully. |
| `24h dose cap reached` on an on-time schedule | Scheduled med configured with cap == doses/day. Raise the cap one above doses/day; spacing enforces the schedule. See "Scheduled vs. PRN". |

## Security notes

- Linking patients to HA users is **presentation-level filtering, not a
  security boundary**. Anyone with HA access to the integration's actions
  can log for any connected patient. For real compartmentalization, use
  separate Medplum projects with separate ClientApplications (one HA config
  entry per project) and AccessPolicies.
- Store credentials only in the config entry; never in YAML or scripts.

## Medication codes

Medication catalog entries require a **verified** RxCUI. The integration
looks it up for you (Configure → Manage medication catalog → look up by
the NDC on the bottle, or by name) — or verify manually at
[RxNav](https://mor.nlm.nih.gov/RxNav)
(`rxnav.nlm.nih.gov/REST/rxcui.json?idtype=NDC&id=...`).
RxNorm normalizes concentrations (100 mg/5 mL → 20 mg/mL), so search by the
normalized form if the bottle text finds nothing. Never guess a code: a
wrong-but-plausible RxCUI poisons the record silently.

## Status

1.3.0 (pre-release) — in active development by a sole maintainer with Lumo
AI assistance (issues welcome, PRs reviewed as time allows). Roadmap:
Medplum Bot push, medication inventory devices, calendar and vitals
logging. Not affiliated with Medplum.
