# =============================================================================
# FILE: custom_components/medplum/services.py
# =============================================================================
"""Service handlers: the write path.

Guardrail design (log_medication): evaluated with a LIVE server query, not
coordinator state — a stale 5-minute-old poll could let a 6th dose slip
through. Cost is one extra query per log call; cheap for this frequency.
Backfilled doses (explicit effective_datetime in the past) are written as-is
and are picked up by the next poll; the guardrail at call time does not
include the not-yet-written resource (documented simplification).
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant.components.logbook import async_log_entry
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util
from homeassistant.helpers import device_registry as dr from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_converter import TemperatureConverter
from homeassistant.const import UnitOfTemperature

from .api import MedplumError
from .const import (
    ASSIGN_KEY,
    ASSIGN_MAX_DOSES_24H,
    ASSIGN_SPACING_H,
    ATTR_MEDICATIONS,
    CAT_DOSE_TEXT,
    CAT_DISPLAY,
    CAT_RXNORM,
    CONF_PATIENTS,
    DOMAIN,
    LOINC_BODY_TEMP,
    LOINC_SYSTEM,
    MED_PAGE_SIZE,
    RXNORM_SYSTEM,
    TEMP_MAX_C,
    TEMP_MIN_C,
    UCUM_CELSIUS,
    UCUM_SYSTEM,
    VS_CATEGORY,
    VS_CATEGORY_SYSTEM,
)
from .coordinator import MedplumCoordinator, effective_catalog_for_entry
from .models import parse_instant

_LOGGER = logging.getLogger(__name__)

SERVICE_LOG_TEMPERATURE = "log_temperature"
SERVICE_LOG_MEDICATION = "log_medication"

LOG_TEMP_SCHEMA = vol.Schema(
    {
        vol.Required("patient_id"): cv.string,
        vol.Required("temperature"): vol.All(
            vol.Coerce(float), vol.Range(min=TEMP_MIN_C, max=TEMP_MAX_C)
        ),
        vol.Optional("effective_datetime"): cv.string,
    }
)

LOG_MED_SCHEMA = vol.Schema(
    {
        vol.Required("patient_id"): cv.string,
        vol.Required("medication"): cv.string,
        vol.Optional("effective_datetime"): cv.string,
        vol.Optional("force", default=False): cv.boolean,
    }
)

def _resolve_patient_id(hass: HomeAssistant, device_id: str) -> str:
    """Resolve a Medplum patient device to its FHIR Patient ID."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError("Unknown device selected")
    for domain, ident in device.identifiers:
        if domain == DOMAIN:
            return ident
    raise ServiceValidationError("Selected device is not a Medplum patient")

def _find_patient(
    hass: HomeAssistant, patient_id: str
) -> tuple[ConfigEntry, MedplumCoordinator, dict[str, Any]]:
    """Locate the loaded entry/coordinator that has this patient connected."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        for patient in entry.data.get(CONF_PATIENTS) or []:
            if patient["id"] == patient_id:
                return entry, entry.runtime_data, patient
    raise HomeAssistantError(
        f"Patient '{patient_id}' is not connected to any loaded Medplum entry. "
        "Check integration options for the exact ID."
    )


def _resolve_effective(call: ServiceCall) -> str:
    """RFC 3339 effective time from the call, defaulting to now."""
    raw = call.data.get("effective_datetime")
    if raw:
        when = parse_instant(str(raw))
        if when is None:
            raise HomeAssistantError(
                f"effective_datetime '{raw}' is not a valid RFC 3339 timestamp"
            )
        return dt_util.as_utc(when).isoformat()
    return dt_util.utcnow().isoformat()


async def _async_handle_log_temperature(hass: HomeAssistant, call: ServiceCall) -> None:
    patient_id = _resolve_patient_id(hass, call.data["device"])
    _entry, coordinator, _patient = _find_patient(hass, patient_id)
    raw = float(call.data["temperature"])
    unit = call.data.get("unit", "celsius")

    if unit == "celsius":
        if not 30.0 <= raw <= 45.0:
            raise ServiceValidationError(
                f"{raw} is implausible for °C (expected 30–45) — check the unit field"
            )
        value_c = raw
    else:  # fahrenheit
        if not 86.0 <= raw <= 113.0:
            raise ServiceValidationError(
                f"{raw} is implausible for °F (expected 86–113) — check the unit field"
            )
        value_c = TemperatureConverter.convert(
            raw, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
        )
    observation = {
        "resourceType": "Observation",
        "status": "final",
        "category": [
            {"coding": [{"system": VS_CATEGORY_SYSTEM, "code": VS_CATEGORY}]}
        ],
        "code": {
            "coding": [
                {
                    "system": LOINC_SYSTEM,
                    "code": LOINC_BODY_TEMP,
                    "display": "Body temperature",
                }
            ]
        },
        "subject": {"reference": f"Patient/{patient_id}"},
        "effectiveDateTime": _resolve_effective(call),
        "valueQuantity": {
            "value": float(value_c),  # JSON number, not string
            "unit": "degC",
            "system": UCUM_SYSTEM,
            "code": UCUM_CELSIUS,
        },
    }
    try:
        created = await coordinator.client.async_create_resource(observation)
    except MedplumError as err:
        raise HomeAssistantError(f"Medplum rejected the observation: {err}") from err
    _LOGGER.info(
        "Logged temperature %s C for patient %s", value_c, patient_id
    )
    _notify(hass, "Temperature", f"{value_c} °C", created)
    await coordinator.async_request_refresh()


async def _async_handle_log_medication(hass: HomeAssistant, call: ServiceCall) -> None:
    patient_id = call.data["patient_id"]
    med_key = call.data["medication"]
    force = call.data.get("force", False)
    entry, coordinator, patient = _find_patient(hass, patient_id)

    assignment = next(
        (a for a in patient.get(ATTR_MEDICATIONS) or [] if a[ASSIGN_KEY] == med_key),
        None,
    )
    if assignment is None:
        raise HomeAssistantError(
            f"'{med_key}' is not assigned to patient '{patient_id}'. "
            "Assign it in integration options first."
        )
    catalog = effective_catalog_for_entry(entry.data)
    rxnorm = catalog[med_key][CAT_RXNORM]

    # --- Live guardrail query ---------------------------------------------
    since = (dt_util.utcnow() - timedelta(hours=24)).isoformat()
    try:
        recent = await coordinator.client.async_search(
            "MedicationAdministration",
            {
                "subject": f"Patient/{patient_id}",
                "code": f"{RXNORM_SYSTEM}|{rxnorm}",
                "_count": str(MED_PAGE_SIZE),
            },
        )
    except MedplumError as err:
        raise HomeAssistantError(f"Guardrail check failed: {err}") from err
    cutoff = dt_util.utcnow() - timedelta(hours=24)
    times = [
        t
        for t in (parse_instant(a.get("effectiveDateTime")) for a in recent)
        if t is not None and t >= cutoff
    ]
    count_24h = len(times)
    max_doses = assignment.get(ASSIGN_MAX_DOSES_24H)
    spacing_h = assignment.get(ASSIGN_SPACING_H)

    violations: list[str] = []
    if max_doses is not None and count_24h >= max_doses:
        violations.append(
            f"24-hour cap reached: {count_24h} of max {max_doses} doses already recorded"
        )
    if times and spacing_h is not None:
        hours_since = (dt_util.utcnow() - max(times)).total_seconds() / 3600.0
        if hours_since < spacing_h:
            violations.append(
                f"Spacing minimum violated: last dose {hours_since:.1f} h ago, "
                f"minimum {spacing_h} h"
            )
    if violations and not force:
        raise HomeAssistantError(
            "Dose refused. " + "; ".join(violations)
            + ". Repeat with force: true to record it anyway."
        )

    administration = {
        "resourceType": "MedicationAdministration",
        "status": "completed",
        "subject": {"reference": f"Patient/{patient_id}"},
        "effectiveDateTime": _resolve_effective(call),
        "medicationCodeableConcept": {
            "coding": [
                {
                    "system": RXNORM_SYSTEM,
                    "code": rxnorm,
                    "display": catalog[med_key].get(CAT_DISPLAY, med_key),
                }
            ]
        },
        "dosage": {
            "text": assignment.get(CAT_DOSE_TEXT)
            or catalog[med_key].get(CAT_DOSE_TEXT, "")
        },
    }
    try:
        created = await coordinator.client.async_create_resource(administration)
    except MedplumError as err:
        raise HomeAssistantError(f"Medplum rejected the administration: {err}") from err
    _LOGGER.info(
        "Logged %s for patient %s (24h count now %s, force=%s)",
        med_key,
        patient_id,
        count_24h + 1,
        force,
    )
    _notify(hass, med_key.replace("_", " "), f"dose #{count_24h + 1} in 24 h", created)
    await coordinator.async_request_refresh()


def _notify(hass: HomeAssistant, what: str, detail: str, created: dict[str, Any]) -> None:
    """Best-effort Logbook entry carrying the server-assigned resource id."""
    async_log_entry(
        hass,
        name="Medplum",
        message=f"{what} recorded ({created.get('resourceType')}/{created.get('id')}) — {detail}",
        domain=DOMAIN,
    )


def async_register_services(hass: HomeAssistant) -> None:
    """Register service handlers.

    IMPORTANT: the coroutine functions are registered DIRECTLY. Wrapping in
    hass.async_create_task would detach the call and swallow
    HomeAssistantError (guardrail refusals would vanish instead of failing
    the service call in the UI). Handlers receive (call) as HA binds them;
    hass closure via functools.partial below.
    """
    import functools

    hass.services.async_register(
        DOMAIN,
        SERVICE_LOG_TEMPERATURE,
        functools.partial(_async_handle_log_temperature, hass),
        schema=LOG_TEMP_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LOG_MEDICATION,
        functools.partial(_async_handle_log_medication, hass),
        schema=LOG_MED_SCHEMA,
    )


def async_unload_services(hass: HomeAssistant) -> None:
    hass.services.async_remove(DOMAIN, SERVICE_LOG_TEMPERATURE)
    hass.services.async_remove(DOMAIN, SERVICE_LOG_MEDICATION)

