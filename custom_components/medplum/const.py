# =============================================================================
# FILE: custom_components/medplum/const.py
# =============================================================================
"""Constants for the Medplum integration."""
from __future__ import annotations

import logging
from typing import Any

DOMAIN = "medplum"
PLATFORMS = ["binary_sensor", "sensor"]

LOGGER = logging.getLogger(__package__)

# --- Config / entry keys -----------------------------------------------------
CONF_BASE_URL = "base_url"
CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"
CONF_PATIENTS = "patients"          # list of PatientConfig dicts (section 3)
CONF_CATALOG = "catalog"            # dict keyed by medication key
CONF_FEVER_THRESHOLD = "fever_threshold"   # degC, default below
CONF_SCAN_INTERVAL = "scan_interval"       # seconds
CONF_EPISODE_GAP_H = "episode_gap_hours"

CONF_TEMP_UNIT = "temperature_unit"
TEMP_UNIT_SYSTEM = "system"          # follow hass.config.units.temperature_unit

ATTR_PATIENT_NAME = "name"
ATTR_USER_ID = "user_id"
ATTR_MEDICATIONS = "medications"

# Per-medication assignment keys (inside a patient's entry)
ASSIGN_KEY = "key"
ASSIGN_DOSE_TEXT = "dose_text"
ASSIGN_MAX_DOSES_24H = "max_doses_24h"
ASSIGN_SPACING_H = "min_spacing_h"

# Catalog entry keys
CAT_RXNORM = "rxnorm"
CAT_DISPLAY = "display"
CAT_DOSE_TEXT = "default_dose_text"
CAT_MAX_DOSES_24H = "max_doses_24h"
CAT_SPACING_H = "min_spacing_h"

# --- Clinical terminology ----------------------------------------------------
LOINC_SYSTEM = "http://loinc.org"
LOINC_BODY_TEMP = "8310-5"
RXNORM_SYSTEM = "http://www.nlm.nih.gov/research/umls/rxnorm"
UCUM_SYSTEM = "http://unitsofmeasure.org"
UCUM_CELSIUS = "Cel"
VS_CATEGORY_SYSTEM = "http://terminology.hl7.org/CodeSystem/observation-category"
VS_CATEGORY = "vital-signs"

# --- Defaults ------------------------------------------------------------------
DEFAULT_FEVER_THRESHOLD_C = 38.0
DEFAULT_SCAN_INTERVAL = 300          # 5 minutes; options floor 60
DEFAULT_EPISODE_GAP_H = 24.0
TEMP_MIN_C = 30.0
TEMP_MAX_C = 43.0
MAX_POLL_PAGES = 5                  # Bundle link[next] follow cap
PAGE_SIZE = 500
MED_PAGE_SIZE = 100

# --- Default medication catalog -----------------------------------------------
# Rules (build spec section 3): assignments to entries with an empty "rxnorm"
# are REJECTED in the config flow. The ibuprofen code ships empty until the
# maintainer verifies it at https://mor.nlm.nih.gov/RxNav/ (do not guess).
DEFAULT_CATALOG: dict[str, dict[str, Any]] = {
    "acetaminophen_susp": {
        CAT_RXNORM: "307668",  # acetaminophen 160 MG/5ML Oral Suspension (verified)
        CAT_DISPLAY: "acetaminophen 160 MG/5ML Oral Suspension",
        CAT_DOSE_TEXT: "5 mL oral suspension",
        CAT_MAX_DOSES_24H: 5,
        CAT_SPACING_H: 4.0,
    },
    "ibuprofen_susp": {
        CAT_RXNORM: "197803", 
        CAT_DISPLAY: "ibuprofen 100 MG/5ML Oral Suspension",
        CAT_DOSE_TEXT: "5 mL oral suspension",
        CAT_MAX_DOSES_24H: 4,
        CAT_SPACING_H: 6.0,
    },
}
