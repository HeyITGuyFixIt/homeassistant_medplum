# Medplum Home Assistant Integration — Roadmap

Vision: a complete way to manage a household's medical data directly in Home Assistant, with Medplum as the source of truth and HA as the cockpit.

Status: **v1.2.0 released.** Phases 2.1 (per-patient dosing, 1.1.0) and 2.2 (NDC medication lookup, 1.2.0 — PR #1) are shipped and behaviorally verified. In progress: **2.3 small wins (1.3.0)** — branch `feature/1.3.0-small-wins` (PR #2): `medplum.update_resource` (amend + soft-delete via `entered-in-error`) and options-flow patient creation with a mandatory duplicate check. Riders on the same branch: rolling-cap refusal wording + scheduled-med guidance (hit while dogfooding a BID antibiotic), formulation-based icons, and a README rewrite. Queued next: **guardrail regimes** (see 2.3a). Release cadence: each Phase 2 subitem lands as one minor — **1.3.0 = 2.3 small wins, 1.4.0 = 2.4 Bot/webhook push, 1.5.0 = 2.5 inventory, and so on.** Semver note: 1.x implies entry-data/schema backward compatibility; breaking changes become 2.0.0 territory (matters if/when published to Marketplace).

---

## Shipped

### Phase 1 — core medication & temperature logging (v1.0.0)

All write paths, read-back entities, guardrails (24h dose cap, minimum spacing), backfill, and reconfigure — behaviorally tested and running in production for the household.

### 2.1 Per-patient dosing (1.1.0 — shipped)

- Preference chain everywhere: **explicit call value → patient's stored dose → error** (service *and* entity buttons).
- Assignment `dose_value`/`dose_unit`, edited via a per-medication step in the options flow (one number+unit per med, pre-filled, required).
- Buttons read their patient's stored dose — tap-to-log dose-correct, zero entry.
- Verified live: dose wizard end-to-end, button dose writes, structured dose Quantity landing in MedicationAdministration.
- Known scars (fixed in flight): registry-time type-confusion crash in `extra_state_attributes` eagerly evaluated at registration; dose-queue IndexError that silently dropped the final wizard submission — anything entered during that window was not persisted.
- First application: Gianna 3.75 mL acetaminophen + 3.75 mL ibuprofen (held at lower band until stably >22 lb — a dosing strategy, not a chart default). Pediatrician-confirmed mg/kg ranges get stamped at the follow-up visit.

### 2.2 NDC medication lookup (1.2.0 — shipped, PR #1)

- **Primary path**: NDC from the bottle → `GET https://rxnav.nlm.nih.gov/REST/rxcui.json?idtype=NDC&id={ndc}` (free, no key, accepts hyphenated 10-digit or 11-digit; leading zeros significant). Multiple candidates are presented, never auto-committed.
- Follow-up per candidate: `/REST/rxcui/{rxcui}/properties.json` → name, tty (show SCD/SBD); optionally `/ndcs.json` to cross-confirm.
- **Fallback path**: name search — `/REST/approximateTerm.json?term={query}`, `/REST/spellingSuggestions.json`. Hint text warns about RxNorm concentration normalization (100 mg/5 mL → 20 mg/mL).
- UX: "Add medication" options step with NDC field → candidate list (concept name + term type) → confirm → prefills `rxnorm` + `display`. RxNav unreachable → graceful degradation to manual entry.
- Standing rule honored: code = Clinical Drug (SCD), display = human preference, decoupled. Never auto-accept a guessed code.
- Testing checklist from the PR still worth exercising on upgrade: bogus-NDC path (expect `lookup_no_match`, no crash) and RxNav-unreachable path (expect manual-entry fallback).

---

## Phase 2 — near term

### 2.3 Small wins (1.3.0)

- `medplum.update_resource` — amend fat-fingered temps via the sensor-attribute/event-captured resource ID. FHIR versioning keeps history automatically; soft-delete cleanup of test dupes rides the same service.
- Patient creation in options flow, **mandatory duplicate check** (`Patient?name={family}&birthdate={dob}` → confirm dialog) before POST. Deposits to disconnected pool; assignment via existing edit path. Do not chain steps. Identity operations get friction deliberately.

### 2.3a Guardrail regimes (queued — standalone minor or folded into 2.5)

`max_doses_24h` currently conflates two clinically different knobs, proven by the first scheduled antibiotic (BID cefdinir, cap 2 / spacing 12): a rolling 24h window is inclusive at both edges, so a cap equal to doses-per-day mathematically refuses a perfectly on-time schedule. Interim fix shipped in 1.3.0 (help text states the +1 rule; refusal names the free-time). The real fix is to make the regime explicit instead of making the user compute a safety offset:

- **New catalog field `regime`** — `scheduled` (ATC) or `prn` (as-needed). Chosen once at catalog time by the person holding the bottle; NOT inferred (suspension suggests PRN-flavored pediatrics, but antibiotics are suspensions too; RxNorm encodes drug identity, not dosing instructions). UI wording must avoid jargon: "On a schedule (antibiotics, courses)" vs. "As needed (pain relievers, fever reducers)".
- **Scheduled regime**: user enters `doses_per_day` (2 for BID — matches the bottle's "twice every 24 hours") + minimum spacing. The internal cap is DERIVED as `doses_per_day + 1` and kept only as a double-press/mis-log tripwire (force-overridable). The user never sees or enters the "+1".
- **PRN regime**: unchanged pair — `max_doses_24h` (the label's daily ceiling, e.g. acetaminophen's 5) + minimum spacing. Both enforced. Rationale for keeping both, since it looks redundant: they guard different failure modes. Spacing is LOCAL (gap to the previous dose — it never objects to 8AM/12PM/4PM/8PM/midnight/4AM, six doses, all gaps 4h); the cap is GLOBAL (cumulative count in 24h). Every OTC analgesic label carries both numbers for exactly this reason — toxicity is driven by both too-close dosing and too-many doses, spread out legally, and the long sick day is when they diverge.
- **Why NOT auto-+1 the existing cap**: silently inflating what the user types weakens the PRN safety ceiling (entering the label's "max 5 doses" and getting an enforced 6 treats a hepatotoxicity bound as a schedule parameter). Same field, opposite roles — that's the conflation to remove.
- **Why NOT spacing-only**: spacing alone genuinely suffices for scheduled meds (a 12h floor bounds density to ~2/day by arithmetic), but for PRN meds the cap is the label's second line — dropping it loses a real toxicity guardrail precisely when symptoms (and dosing frequency) spike.
- **Backward compatibility**: entries without `regime` keep current behavior (PRN semantics); no entry-data migration needed if the derived cap is computed at enforcement time. Every fix lands in a commit + version bump; scope sizing says standalone minor — but 2.5 (inventory) touches the same catalog layer heavily, so folding it there is the natural alternate if sequencing allows.

### 2.3b Deceased patient marking (queued — small)

Explicitly REJECTED first, so it doesn't get re-litigated: patient deletion from HA. Disconnect already covers "remove from HA" (and never touches Medplum — standing principle); true deletion of a test patient belongs in the Medplum admin console directly, where the deliberateness is proportionate to the irreversibility. FHIR referential integrity means deleting a Patient orphans every Observation/MedicationAdministration referencing them — a data-integrity wound in the source of truth, one misclick away from a config flow. A deceased family member's records must persist regardless, which kills the main "real" use case for deletion.

The legitimate missing piece is FHIR's own modeling of that situation:

- **`Patient.deceasedBoolean` + `deceasedDateTime`** — the medically correct "this family member has died" marker: record persists, status changes. Slot into the existing edit-patient flow (yes/date field), mirroring the 2.3 duplicate-check confirm-before-write pattern.
- Downstream effects when it ships: keep history/entities visible (their record is the point), exclude from active-care surfaces (med-due reminders, inventory rounds decrementing — cooperates with 2.5's rounds-based math).
- Same shape applies to a patient who *left the household* (moved out, custody change): disconnect for active care, retain the record.

### 2.4 Bot/webhook push (1.4.0)

- Medplum Bot POSTs resource-created events to an HA webhook → polling latency disappears.
- Unlocks server-side logic later: "med overdue" reminders living in Medplum where they belong.

### 2.5 Medication inventory devices (~1.5.0)

Makes medications first-class addressable things; fixes service medication selection structurally; enables stock tracking.

- **Three layers**: catalog (config: what exists, `track_inventory`, `low_threshold_rounds` overrides) / assignment (who takes what, with 2.1's `dose_value`/`dose_unit`) / inventory (entities).
- **One device per catalog entry** (physical cabinet item): `number.{med}_stock` (editable, native unit — mL for liquids, count for tablets; restock = set the number), `binary_sensor.{med}_low` (rounds-based), optional doses-today sensor.
- **Translation pipeline**: dose logged for X with med M → X's assignment dose in M's native unit (tablets = 1.0) → subtract from M's inventory. Decrement lives inside `log_medication_internal` — both entry paths update inventory, cannot fork. FHIR `dosage.dose` (the structured Quantity shipped in 1.0.0) is what the subtractor reads.
- **Thresholds in rounds**, not absolute quantities: a round = one dose per assigned patient at their own prescribed amount. `binary_sensor.low` fires when rounds remaining ≤ N. **Default N = 2** (2 AM fever sized: dose everyone tonight and tomorrow morning with a day's grace to restock). Self-maintaining (recalculates when patients/doses change); the knob is a sentence a parent understands. Per-med overrides: 3 for critical-or-hard-to-obtain, 1 for cheap everywhere-stock basics.
- Explicitly rejected: absolute mL thresholds (go stale silently), largest-dose-only math (miscounts overlapping fevers), one-round alerts (fires and empties almost together → alert fatigue → dead feature).
- **Where inventory lives — a stated principle, not an accident**: inventory is household logistics, not clinical data. FHIR's nearest concepts (SupplyRequest, MedicationDispense) are institution-shaped with no household consumer. **Inventory lives in HA state only, never written to Medplum.** Deliberate exception to "Medplum is the source of truth": Medplum holds the medical record, HA holds the household's logistics.
- README states plainly: inventory is a convenience estimate corrected by humans, not an accounting system. Doses logged while HA is down drift the count; the editable number is the correction valve. Stale assignment doses drift ledger and threshold identically.
- **Shopping list: zero integration code** — `binary_sensor.*_low` + one automation to `todo.add_item`. Ship entities; provide the snippet in the README.
- Service medication picker dissolves: medications become devices; picker becomes the proven device-selector pattern (Patient and Medication fields symmetric).

### 2.6 Calendar integration (FHIR Appointment) (1.6.0)

One `calendar` platform entity per connected patient (+ possibly a household calendar), plus a `create_appointment` service.

- **Read**: coordinator poll of `GET /fhir/R4/Appointment?actor=Patient/{id}&status=...&_count=...`. Prerequisite probe (the `date`-on-MedicationAdministration lesson): verify Medplum indexes `actor`/`status` on Appointment before designing the query; plan client-side fallback filtering.
- **Write**: `create_appointment` — device picker, datetime fields, description; same pattern as `log_temperature`. Not a bridge into pediatrician EHRs — for household-reference appointments (specialist consults, follow-ups, retroactively "fever episode #4, took her in Tuesday").
- **Status mapping**: FHIR lifecycle is rich (proposed/pending/booked/arrived/fulfilled/cancelled/noshow). Poll must not surface cancelled/noshow; config toggle for showing fulfilled/past as events (historical-record use).
- **Participant nuance**: appointments involve parents as participants, not just patients. V1: calendars keyed by patient, description carries the rest.
- **Out of scope, v1**: Google Calendar sync, .ics publishing — classic scope creep; HA-native calendar entities are already usable/shareable.

### 2.7 Vitals logging (1.7.0)

Generalize the temperature machinery to more coded Observations. The fever pipeline (LOINC-coded write → poll → entity with `state_class: measurement` → history attributes → episode logic where applicable) is proven; each new vital is a configuration of it, not new architecture. Renamed from "Growth & vitals" — the set has grown past pediatric-centric use.

- **Body weight — first citizen** (LOINC 29463-7): `medplum.log_weight` service (device picker + `weight_value`/`weight_unit` lbs|kg|oz + `effective_datetime` for backfill — the growth-track data from the other conversation is a backfill job, same as the fever history was).
  - Weight sensor per patient, `state_class: measurement`, long-term statistics — the growth curve renders in HA's native graphs for free. `reading_history` attribute pattern carries the series.
  - Downstream payoff: the **dose-band assistant** — automation/template logic that flags when a stored dose (Gianna at 3.75 mL, waiting to clear 22 lb "stably") should be revisited against the latest weight. The stored doses from 2.1 become weight-aware: system nudges you at the band boundary instead of you noticing at a checkup. Weight-band boundaries per medication live in the catalog (optional field).
- **Height/length** (LOINC 8302-2 / 8306-3): same service shape (`log_height`, cm|in); pediatric growth charts need both axes eventually.
- **Head circumference** (LOINC 9843-4): the third infant-checkup staple.
- **Blood pressure** (LOINC 85354-9 panel, components 8480-6 systolic / 8462-4 diastolic): `medplum.log_blood_pressure` with separate systolic/diastolic fields. Stored as one Observation with two `component` values (the FHIR-correct shape), not two Observations. Sensor state = systolic, diastolic as an attribute (or a combined "120/80" state if cleaner); both values feed long-term statistics for trend graphs.
- **Heart rate** (LOINC 8867-4): `medplum.log_heart_rate`, bpm — simplest of the set; single-value Observation exactly like temperature with a different LOINC code.
- Design note: these are all the same service/entity pattern parameterized by code — implement as one internal `_log_observation` with per-vital schemas, not copy-pasted handlers. Conversion: FHIR canonical units are metric (kg, cm); store canonical (`kg`/`cm`), display via the entry unit settings and HA's native conversion, exactly like Celsius/temperature. BP and heart rate carry no unit conversion concerns (`mm[Hg]`, `/min` are fixed).

### 2.8 Clinical records expansion (tiered) (1.8.0+)

The organizing UX: **a one-stop medical dashboard page per patient** — conditions, allergies, immunizations, labs, procedures, encounters, documents, one organized view per kid. Most of this tier is *store the data in Medplum; entities only where logic earns them.*

**Tier A — earn component work (build):**
- **AllergyIntolerance medication cross-check**: in `log_medication_internal`'s existing guardrail pattern — before writing, query `AllergyIntolerance?patient=X`; if the logged medication's RxNorm maps onto a recorded medication allergy, **refuse loudly, force-overridable** (same refusal UX as dose cap, one added query). `criticality` decides refuse vs. warn-in-Logbook (low-severity intolerance = warning). Turns existing machinery into decision support — the standout integration.
- **Lab Observations / DiagnosticReport**: per-panel entities and trend sensors for recurring household needs (anemia tracking across cycles, CMV/CBC/CMP results). Generalizes the proven `state_class: measurement` lab-value graph to any numeric lab. Also a `ServiceRequest`-backed "pending results" binary sensor per patient ("awaiting CMV labs" as dashboard state, not memory).
- `record_allergy` service (patient, category, substance, criticality, reaction notes) — trivial shape, same as `log_temperature`. Allergies are the one data class where hospital-grade correctness matters if anyone else ever reads the record.

**Tier B — store the data; render on the medical page (list/timeline entities, no logic):**
- **Condition** — the problem list (fever syndrome, PCOS, gluten sensitivity, sinus history); active/resolved status; one entity or attribute list per patient.
- **Procedure** — surgeries/interventions (tonsillectomy, gallbladder, turbinate) as a list on the medical page; *also representable as calendar events* for timeline view.
- **Encounter** — office/ER/telehealth visits as structured data; feeds the medical page list AND the calendar ("fever episode 4 → ER encounter → negative RSV/flu/strep panel"); complements Appointment.
- **Immunization** — per-kid records, lot numbers; "due for X?" diagnostics; school-form answer engine.
- **DocumentReference** — doctor letters, discharge PDFs, indexed per patient; "recent documents" list on the medical page (link out, no preview v1).

**Tier C — noted, parked:**
- **QuestionnaireResponse** — structured symptom journal (one-tap "how's she acting today?" buttons); more portable than Logbook entries.
- **FamilyMemberHistory**, **Flag** (active warnings: "grandmother immunocompromised"), **CarePlan/CareTeam**.
- Dietary guardrails beyond visibility (recipe/grocery querying per-person allergen lists) — Phase 3-sized.

**Dashboard page note (cross-cutting)**: the per-patient medical page consumes everything — episode ledger, dose guardrails, reading history, growth curve, vitals trends (BP/HR), Tier B lists, calendar links. It's a Lovelace composition exercise over existing+new entities, not a component feature; ship a YAML example in the README as entities land.

### 2.9 Record import & reconciliation (~1.9.0)

Import historical records from the providers you actually use — the pediatrician's C-CDA export and MyChart (Epic) downloads — **with reviewed merging, not blind import**. Promoted from Phase 3: the household already holds manual entries that any provider document will re-describe, so merging is the core feature, not an edge case.

**Why this is tractable:** Medplum ships C-CDA support natively — the `@medplum/ccda` converter (`convertCcdaToFhir`, bridging through the IPS format) and FHIR server operations `Patient/{id}/$ccda-import` / `$ccda-export`. **The parsing/conversion layer is not ours to build.** Per the standing principle: probe `$ccda-import`'s semantics in our instance before trusting it — whether it blind-appends, dedupes, or needs enabling.

**Source formats to support (what the portals actually export):**
- **C-CDA XML** (`.xml`) — the machine-readable export every certified US EHR must produce (Cures Act). Both the pediatrician's system and MyChart emit this. **One importer covers both sources.**
- **IHE XDM ZIP** (`.zip`) — MyChart's full-record download: a ZIP of `DOC0001.XML`, `DOC0002.XML`… plus a human-readable PDF. Supporting it is nearly free: unzip, feed each DOC through the same path. Accept `.xml` and `.zip` at the same upload step.
- **PDF** — individual test results and human-readable summaries. Never parse; store as `DocumentReference` (rides 2.8 Tier B) so letters land on the medical page like discharge letters.
- **Out of scope**: FHIR via the patient-access API (MyChart connected apps) — requires registering an OAuth client with the health system and turns file import into a sync problem. Note it; don't build it.

**The merge pipeline — where the real work lives.** Blind `$ccda-import` is a duplication machine: the doc re-describes fevers, meds, and checkups you already entered. Therefore:
- **Stage, never import directly.** Converted resources land in a staging area (the disconnected-pool concept from 2.3, generalized), not the canonical patient. Staging means a "loser" in a merge decision simply never gets created — no post-hoc deletion dance on mis-merges.
- **Patient-level matching first**: demographic scoring (DOB exact match, fuzzy name, gender, address) → ranked candidates → user picks "this is Gianna" / "new person." An extended version of the 2.3 duplicate-check pattern.
- **Resource-level matching**: same type + code overlap + temporal proximity (the doc's 101.2 at 2:15 PM vs. your manually-logged 101.2 at 2:15 PM) → side-by-side review: **keep both / prefer mine / prefer imported**. Never auto-resolve — same confirm-before-write rule as identity operations, because a mis-merged medical record is worse than a duplicate.
- **Medication reconciliation** as its own sub-step: imported meds (often with RxNorm codes) offered as catalog candidates or links to existing catalog entries — this is where C-CDA meds meet 2.1's stored doses.
- **Idempotency**: fingerprint the source document; re-uploading the same file reports "already imported, here's what happened last time."

**Sequencing rationale:** placed after 2.8 because the C-CDA sections map exactly onto Tier B resources (problems→Condition, results→Observation/DiagnosticReport, immunizations, encounters, procedures, vitals) — the storage entities must exist before the importer has somewhere to put things. Hedge: if the pediatrician's export proves vitals/labs/immunizations-heavy, a narrow "Observation-backed import only" slice can jump the queue ahead of full 2.8.

---

## Phase 3 — needs new infrastructure

- **Zeroconf autodiscovery**: manifest `zeroconf: ["_medplum._tcp.local."]`. Medplum broadcasts nothing — needs an avahi line or tiny mDNS sidecar beside the compose stack. Prefills `base_url` only, never credentials. Payoff is for other self-hosters installing from HACS/Marketplace.
- ~~**Bundle importer**: transaction Bundle POST for bulk historical record import~~ — superseded by 2.9 (C-CDA/XDM import with reviewed merging); the YAML bundle script covers ad-hoc FHIR bundle loading in the interim.
- **Reminders / per-user pages**: user linkage + Bot push; Assist intents resolving caller user → patient ("when was my last temperature?").
- **Recipe/grocery allergen queries** (if 2.8 Tier A allergy work proves the data's there).

---

## Standing principles

- Medplum is the source of truth for **clinical data**; HA state is disposable and rebuilds from polls. **Stated exception:** household inventory/logistics lives in HA only.
- Patient creation and medication codes are identity operations: confirm-before-write; duplicates and guessed codes poison data silently.
- Every fix lands in a commit + version bump before it lands in testing; tag stable checkpoints (`v1.1.0`, …) so they surface as Marketplace releases.
- AccessPolicy scoping on the dedicated `home-assistant` ClientApplication; 403s from new resource types are the correct loud failure.
- Presentation-level user linkage is not a security boundary; enforcement lives in Medplum AccessPolicies/projects.
- Validation errors use `ServiceValidationError`/`HomeAssistantError` — refusals must always surface loudly on every entry path.
- Units are explicit on the authoring path, config-followed on the display path, canonical (Celsius, `Cel`, UCUM) in storage. Structured dose Quantities (mad-1 compliant) carry what was actually administered. Same canonical-storage rule extends to 2.7: kg/cm in FHIR, display units at the entity layer.
- Assume no FHIR search parameter is indexed until probed — filter client-side by default (proven: `date` on MedicationAdministration silently dropped; `code` on Observation verified working).
- Schema fields must tolerate explicit `null` (`vol.Any(None, ...)`) — the Actions UI sends nulls for untouched optional fields.
