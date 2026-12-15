"""Constants for the Medplum integration."""
from __future__ import annotations

from typing import Any

DOMAIN = "medplum"
MANUFACTURER = "Medplum"

# ---------------------------------------------------------------------------
# Connection config (config flow step 1)
# ---------------------------------------------------------------------------
CONF_BASE_URL = "base_url"
CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"

# ---------------------------------------------------------------------------
# Config entry data keys
# ---------------------------------------------------------------------------
CONF_PATIENTS = "patients"  # list of per-patient dicts
ATTR_MEDICATIONS = "medications"  # per-patient assigned medication list
ATTR_CATALOG = "medication_catalog"  # entry-level: the full medication catalog
ATTR_USER_ID = "user_id"  # optional linked HA user id (nullable)

# Per-patient dict shape (documented contract, consumed by coordinator):
# {
#     "id": "<medplum patient id>",
#     "name": "Kid 3",
#     "medications": [
#          {"key": "acetaminophen_susp",
#          "dose_text": "5 mL oral suspension",       # optional per-patient override
#          "max_doses_24h": 5,                        # optional per-patient override
#          "min_spacing_h": 4},                       # optional per-patient override
#     ],
#     "user_id": None,
# }

# ---------------------------------------------------------------------------
# Catalog keys (catalog entries share this shape)
# ---------------------------------------------------------------------------
CAT_KEY = "key"
CAT_RXNORM = "rxnorm"
CAT_DISPLAY = "display"
CAT_DOSE_TEXT = "dose_text"
CAT_MAX_DOSES_24H = "max_doses_24h"
CAT_MIN_SPACING_H = "min_spacing_h"
CAT_FORMULATION = "formulation"  # liquid|tablet|capsule|injection|cream|other

# ---------------------------------------------------------------------------
# Fever episode settings (entry-level options, with defaults)
# ---------------------------------------------------------------------------
CONF_FEVER_THRESHOLD = "fever_threshold"  # degrees C
CONF_EPISODE_GAP_H = "episode_gap_hours"
DEFAULT_FEVER_THRESHOLD = 38.0
DEFAULT_EPISODE_GAP_H = 24.0

# ---------------------------------------------------------------------------
# Temperature display unit (entry-level option)
# ---------------------------------------------------------------------------
CONF_TEMP_UNIT = "temperature_unit"
TEMP_UNIT_SYSTEM = "system"  # sentinel: follow hass.config.units.temperature_unit

# ---------------------------------------------------------------------------
# FHIR terminologies
# ---------------------------------------------------------------------------
LOINC_SYSTEM = "http://loinc.org"
LOINC_BODY_TEMP = "8310-5"
RXNORM_SYSTEM = "http://www.nlm.nih.gov/research/umls/rxnorm"
UCUM_SYSTEM = "http://unitsofmeasure.org"
OBSERVATION_CATEGORY_SYSTEM = (
    "http://terminology.hl7.org/CodeSystem/observation-category"
)

# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------
SCAN_INTERVAL_MINUTES = 5
PAGE_SIZE = 500  # patient discovery page size
MED_PAGE_SIZE = 100  # MedicationAdministration page size per patient/med
MAX_POLL_PAGES = 10  # pagination safety cap
MED_WINDOW_DAYS = 7  # poll 7 days of administrations (spec said 24h; too narrow
# ... for hours_since_last_dose after a quiet day). Guardrails filter to 24h
# ... client-side; Medplum does not index `date` on MedicationAdministration.
MAX_TEMPS_KEPT = 500

# ---------------------------------------------------------------------------
# Services
# ---------------------------------------------------------------------------
SERVICE_LOG_TEMPERATURE = "log_temperature"
SERVICE_LOG_MEDICATION = "log_medication"
ATTR_DEVICE_ID = "device"
ATTR_TEMPERATURE = "temperature"
ATTR_UNIT = "unit"
ATTR_TARGET = "target"  # log_medication: picked medication log-button entity
ATTR_EFFECTIVE_DATETIME = "effective_datetime"
ATTR_FORCE = "force"
ATTR_SOURCE_VALUE = "original_value"  # Logbook audit: what the caller typed
ATTR_SOURCE_UNIT = "original_unit"

# ---------------------------------------------------------------------------
# Resource amendment / soft-delete (Phase 2.3)
# ---------------------------------------------------------------------------
SERVICE_UPDATE_RESOURCE = "update_resource"
ATTR_RESOURCE_TYPE = "resource_type"
ATTR_RESOURCE_ID = "resource_id"
ATTR_ACTION = "action"
ACTION_AMEND = "amend"
ACTION_SOFT_DELETE = "soft_delete"
ATTR_VALUE = "value"  # amended Observation value (stored unit preserved)
ATTR_DOSE_VALUE = "dose_value"  # amended MedicationAdministration amount
ATTR_DOSE_UNIT = "dose_unit"  # amended dose unit: ml | mg | tab

# Plausibility ranges per service-call unit (enforced live in the handler;
# the static selector bounds 30-115 are only a typo net)
CELSIUS_RANGE = (30.0, 45.0)
FAHRENHEIT_RANGE = (86.0, 113.0)

# ---------------------------------------------------------------------------
# Formulation -> icon (presentation only; never read by any write path)
# ---------------------------------------------------------------------------
FORMULATION_ICONS = {
    "liquid": "mdi:bottle-tonic-plus",
    "tablet": "mdi:pill",
    "capsule": "mdi:pill",
    "injection": "mdi:needle",
    "cream": "mdi:medication",
    "other": "mdi:medication",
}
FORMULATION_OPTIONS = {
    "": "Unspecified",
    "liquid": "Liquid (suspension, syrup, solution)",
    "tablet": "Tablet",
    "capsule": "Capsule",
    "injection": "Injection",
    "cream": "Cream / ointment / topical",
    "other": "Other",
}

# ---------------------------------------------------------------------------
# Default medication catalog (SEED ONLY)
# Since 1.2.0 the catalog lives in entry data; this list seeds fresh
# installs and migrates pre-1.2.0 entries. Entries are ordinary catalog
# rows after seeding: editable, removable, not special.
# Codes are VERIFIED; do not add entries with guessed RxCUIs.
# Rule: code = Clinical Drug (SCD) concept, display = human-preferred label.
# ---------------------------------------------------------------------------
DEFAULT_CATALOG: list[dict[str, Any]] = [
    {
        CAT_KEY: "acetaminophen_susp",
        CAT_RXNORM: "307668",
        CAT_FORMULATION: "liquid",
        # acetaminophen 160 MG/5ML Oral Suspension (verified via NDC 56062-590-16)
        CAT_DISPLAY: "Acetaminophen 160 mg/5 mL suspension",
        CAT_DOSE_TEXT: "5 mL oral suspension",
        CAT_MAX_DOSES_24H: 5,
        CAT_MIN_SPACING_H: 4,
    },
    {
        CAT_KEY: "ibuprofen_susp",
        CAT_RXNORM: "197803",
        CAT_FORMULATION: "liquid",
        # ibuprofen 20 MG/ML Oral Suspension (verified via NDC 0363-0897-26)
        CAT_DISPLAY: "Ibuprofen 100 mg/5 mL suspension (20 mg/mL)",
        CAT_DOSE_TEXT: "5 mL oral suspension",
        CAT_MAX_DOSES_24H: 4,
        CAT_MIN_SPACING_H: 6,
    },
]
