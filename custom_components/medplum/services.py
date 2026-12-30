"""Service handlers: the write path into Medplum."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    ATTR_DEVICE_ID,
    ATTR_EFFECTIVE_DATETIME,
    ATTR_FORCE,
    ATTR_TARGET,
    ATTR_SOURCE_UNIT,
    ATTR_SOURCE_VALUE,
    ATTR_TEMPERATURE,
    ATTR_UNIT,
    CAT_DISPLAY,
    CAT_MAX_DOSES_24H,
    CAT_MIN_SPACING_H,
    CAT_RXNORM,
    CELSIUS_RANGE,
    CONF_PATIENTS,
    DOMAIN,
    FAHRENHEIT_RANGE,
    LOINC_BODY_TEMP,
    LOINC_SYSTEM,
    OBSERVATION_CATEGORY_SYSTEM,
    RXNORM_SYSTEM,
    SERVICE_LOG_MEDICATION,
    SERVICE_LOG_TEMPERATURE,
    ATTR_RESOURCE_TYPE,
    ATTR_RESOURCE_ID,
    ATTR_ACTION,
    ACTION_AMEND,
    ACTION_SOFT_DELETE,
    ATTR_VALUE,
    ATTR_DOSE_VALUE,
    ATTR_DOSE_UNIT,
    UCUM_SYSTEM,
)
import voluptuous as vol

from .api import MedplumClient, MedplumError
from .models import (
    DoseRecord,
    evaluate_guardrail,
    parse_administrations
)

_LOGGER = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Resolution helpers
# ----------------------------------------------------------------------
def resolve_patient_id(hass: HomeAssistant, device_id: str) -> str:
    """Resolve a Medplum patient device to its FHIR Patient ID."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise HomeAssistantError("Unknown device selected")
    for domain, ident in device.identifiers:
        if domain == DOMAIN:
            return ident
    raise HomeAssistantError("Selected device is not a Medplum patient")


def find_patient_conf(hass: HomeAssistant, patient_id: str) -> dict[str, Any]:
    """Locate the patient config + its owning entry across all Medplum entries."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        for conf in entry.data.get(CONF_PATIENTS, []):
            if conf["id"] == patient_id:
                return conf
    raise HomeAssistantError(
        f"Patient {patient_id} is not connected in any Medplum entry"
    )


def parse_effective(value: Any) -> datetime:
    """Coerce the service's datetime field to an aware UTC datetime (now if absent).

    Timezone-less inputs are interpreted in HA's configured timezone —
    the datetime selector submits naive values. Reading FHIR remains
    strict; authoring assumes local time.
    """
    from homeassistant.util import dt as dt_util

    if value is None:
        return dt_util.utcnow()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
        return value
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise HomeAssistantError(
            "effective_datetime must be an ISO datetime (e.g. 2026-12-08T21:14:00"
            " or with an explicit timezone offset)"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    return dt_util.as_utc(parsed)


# ----------------------------------------------------------------------
# Temperature
# ----------------------------------------------------------------------
async def async_handle_log_temperature(hass: HomeAssistant, call: ServiceCall) -> None:
    """Validate + convert, then write a coded FHIR Observation."""
    _LOGGER.info("log_temperature called: data=%s", {k: v for k, v in call.data.items()})
    patient_id = resolve_patient_id(hass, call.data[ATTR_DEVICE_ID])
    patient_conf = find_patient_conf(hass, patient_id)

    raw = float(call.data[ATTR_TEMPERATURE])
    unit = str(call.data.get(ATTR_UNIT, "celsius")).lower()
    if unit not in ("celsius", "fahrenheit"):
        raise HomeAssistantError(f"Unknown unit '{unit}' — use celsius or fahrenheit")

    if unit == "celsius":
        lo, hi = CELSIUS_RANGE
        if not lo <= raw <= hi:
            raise HomeAssistantError(
                f"{raw} is implausible for °C (expected {lo:g}–{hi:g}) — check the unit field"
            )
        value_c = raw
    else:
        lo, hi = FAHRENHEIT_RANGE
        if not lo <= raw <= hi:
            raise HomeAssistantError(
                f"{raw} is implausible for °F (expected {lo:g}–{hi:g}) — check the unit field"
            )
        value_c = TemperatureConverter.convert(
            raw, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
        )

    when = parse_effective(call.data.get(ATTR_EFFECTIVE_DATETIME))

    observation = {
        "resourceType": "Observation",
        "status": "final",
        "category": [
            {"coding": [{"system": OBSERVATION_CATEGORY_SYSTEM, "code": "vital-signs"}]}
        ],
        "code": {"coding": [{"system": LOINC_SYSTEM, "code": LOINC_BODY_TEMP,
                             "display": "Body temperature"}]},
        "subject": {"reference": f"Patient/{patient_id}"},
        "effectiveDateTime": when.isoformat(),
        "valueQuantity": {
            "value": round(value_c, 2),  # JSON number — never a string
            "unit": "degC",
            "system": UCUM_SYSTEM,
            "code": "Cel",
        },
    }

    runtime = _runtime_for_patient(hass, patient_id)
    try:
        created = await runtime["client"].async_create("Observation", observation)
    except MedplumError as err:
        raise HomeAssistantError(f"Medplum rejected the observation: {err}") from err

    hass.bus.async_fire(
        "medplum_temperature_logged",
        {
            "patient": patient_conf.get("name", patient_id),
            "temperature": round(value_c, 2),
            ATTR_SOURCE_VALUE: raw,
            ATTR_SOURCE_UNIT: unit,
            "observation_id": created.get("id"),
        },
    )
    _LOGGER.info(
        "Logged temperature for %s: %s°C (from %s %s)",
        patient_conf.get("name"), round(value_c, 2), raw, unit,
    )
    if coordinator := runtime.get("coordinator"):
        await coordinator.async_request_refresh()

# ----------------------------------------------------------------------
# Medication (shared write path)
# ----------------------------------------------------------------------
_DOSE_LABELS = {"ml": "mL", "mg": "mg", "tab": "tablet(s)"}

def _dose_quantity(value: float, unit: str | None) -> tuple[str, dict[str, Any]]:
    """Build (dose_text, FHIR Quantity) for an explicit amount."""
    unit = (unit or "ml").lower()
    label = _DOSE_LABELS[unit]
    dose_text = f"{value:g} {label}"
    if unit in ("ml", "mg"):
        return dose_text, {
            "value": value,
            "unit": label,
            "system": UCUM_SYSTEM,
            "code": label,
        }
    # tablets are counts, not UCUM quantities
    return dose_text, {"value": value}


async def log_medication_internal(
    hass: HomeAssistant,
    patient_conf: dict[str, Any],
    med_conf: dict[str, Any],
    when: datetime,
    force: bool,
    dose_value: float | None = None,
    dose_unit: str | None = None,
) -> dict[str, Any]:
    """Guardrail-checked MedicationAdministration write.

    BOTH entry paths (service handler and buttons) funnel through here —
    the 0.1.0 fire-and-forget bug that swallowed guardrail refusals cannot
    return via a new call site, because there is only one validation path
    and it raises.
    """
    patient_id = patient_conf["id"]
    rxnorm = med_conf.get(CAT_RXNORM)
    if not rxnorm:
        raise HomeAssistantError(
            f"Medication '{med_conf.get(CAT_DISPLAY)}' has no verified RxNorm code"
        )

    if dose_value is not None:
        dose_text, dose_qty = _dose_quantity(dose_value, dose_unit)
    else:
        stored = med_conf.get("dose_value")
        if stored is None:
            raise HomeAssistantError(
                f"No dose configured for {med_conf.get(CAT_DISPLAY)} on "
                f"{patient_conf.get('name')} — set it via Configure → "
                f"Edit a patient's medications"
            )
        dose_text, dose_qty = _dose_quantity(float(stored), med_conf.get("dose_unit"))

    runtime = _runtime_for_patient(hass, patient_id)
    client: MedplumClient = runtime["client"]

    # Recent doses of this drug (client-side window; see coordinator note)
    admins_raw = await client.async_search(
        "MedicationAdministration",
        {
            "subject": f"Patient/{patient_id}",
            "code": f"{RXNORM_SYSTEM}|{rxnorm}",
            "_count": "100",
        },
    )
    doses = [
        d
        for d in parse_administrations(
            [e.get("resource", {}) for e in admins_raw if "resource" in e]
        )
        if d.when <= when  # future doses never constrain a past one
    ]

    verdict = evaluate_guardrail(
        [d for d in doses if d.when >= when - timedelta(hours=24)],
        int(med_conf.get(CAT_MAX_DOSES_24H, 5)),
        float(med_conf.get(CAT_MIN_SPACING_H, 4)),
        when,
    )
    if verdict.refusal and not force:
        raise HomeAssistantError(verdict.refusal)

    administration = {
        "resourceType": "MedicationAdministration",
        "status": "completed",
        "subject": {"reference": f"Patient/{patient_id}"},
        "medicationCodeableConcept": {
            "coding": [{"system": RXNORM_SYSTEM, "code": rxnorm,
                        "display": med_conf.get(CAT_DISPLAY)}]
        },
        "effectiveDateTime": when.isoformat(),
        "dosage": {
            "text": dose_text,
            "dose": dose_qty,
        },
    }
    try:
        created = await client.async_create("MedicationAdministration", administration)
    except MedplumError as err:
        raise HomeAssistantError(f"Medplum rejected the administration: {err}") from err

    hass.bus.async_fire(
        "medplum_medication_logged",
        {
            "patient": patient_conf.get("name", patient_id),
            "medication": med_conf.get(CAT_DISPLAY),
            "rxnorm": rxnorm,
            "administration_id": created.get("id"),
            "forced": bool(force and verdict.refusal),
            "refused_then_forced": verdict.refusal,
        },
    )
    _LOGGER.info(
        "Logged %s for %s%s",
        med_conf.get(CAT_DISPLAY),
        patient_conf.get("name"),
        " (guardrail overridden)" if force and verdict.refusal else "",
    )
    if coordinator := runtime.get("coordinator"):
        await coordinator.async_request_refresh()
    return created


# ----------------------------------------------------------------------
# Resource amendment / soft-delete (Phase 2.3)
# ----------------------------------------------------------------------
async def async_handle_update_resource(hass: HomeAssistant, call: ServiceCall) -> None:
    """Amend or soft-delete an existing Observation/MedicationAdministration.

    Amend = GET the current resource, patch the provided fields, PUT the
    whole thing — Medplum's FHIR versioning keeps every prior revision
    automatically, so an amended temperature still has its full history.
    Soft-delete marks the resource 'entered-in-error': the cleanup path
    for test dupes. Nothing here hard-deletes.

    The device picks the patient; the resource's subject must match, so a
    typo'd ID can never modify another family member's record.
    """
    patient_id = resolve_patient_id(hass, call.data[ATTR_DEVICE_ID])
    resource_type = str(call.data[ATTR_RESOURCE_TYPE])
    resource_id = str(call.data[ATTR_RESOURCE_ID]).strip()
    action = str(call.data.get(ATTR_ACTION) or ACTION_AMEND)
    if action not in (ACTION_AMEND, ACTION_SOFT_DELETE):
        raise HomeAssistantError(
            f"Unknown action '{action}' — use amend or soft_delete"
        )
    if resource_type not in ("Observation", "MedicationAdministration"):
        raise HomeAssistantError(
            "update_resource supports Observation and MedicationAdministration "
            f"only, not {resource_type}"
        )

    runtime = _runtime_for_patient(hass, patient_id)
    client: MedplumClient = runtime["client"]

    try:
        current = await client.async_read(resource_type, resource_id)
    except MedplumError as err:
        raise HomeAssistantError(
            f"Could not read {resource_type}/{resource_id}: {err}"
        ) from err
    if not current:
        raise HomeAssistantError(
            f"{resource_type}/{resource_id} not found — find the ID in the "
            "patient's sensor attributes (observation_id / "
            "last_administration_id) or listen for the "
            "medplum_temperature_logged / medplum_medication_logged event "
            "at log time"
        )

    subject_ref = ((current.get("subject") or {}).get("reference")) or ""
    if subject_ref != f"Patient/{patient_id}":
        raise HomeAssistantError(
            f"{resource_type}/{resource_id} belongs to "
            f"{subject_ref or 'no subject'} — refusing to modify another "
            "patient's record with this device"
        )

    updated = dict(current)

    if action == ACTION_SOFT_DELETE:
        updated["status"] = "entered-in-error"
    else:  # amend
        if resource_type == "Observation":
            vq = current.get("valueQuantity")
            if vq is None:
                raise HomeAssistantError(
                    "This Observation has no valueQuantity to amend — "
                    "soft-delete it and re-log instead"
                )
            vq = dict(vq)
            new_val = call.data.get(ATTR_VALUE)
            if new_val is not None:
                vq["value"] = float(new_val)
            updated["valueQuantity"] = vq
        else:  # MedicationAdministration
            dosage = dict(current.get("dosage") or {})
            dose_val = call.data.get(ATTR_DOSE_VALUE)
            dose_unit = call.data.get(ATTR_DOSE_UNIT)
            if dose_val is not None or dose_unit is not None:
                dq = dict(dosage.get("dose") or {})
                if dq.get("value") is None and dose_val is None:
                    raise HomeAssistantError(
                        "This administration stores no dose amount — "
                        "provide dose_value to amend it"
                    )
                if dose_val is not None:
                    dq["value"] = float(dose_val)
                if dose_unit is not None:
                    unit = str(dose_unit).lower()
                    label = _DOSE_LABELS.get(unit)
                    if label is None:
                        raise HomeAssistantError(
                            f"Unknown dose unit '{dose_unit}' — use ml, mg or tab"
                        )
                    if unit in ("ml", "mg"):
                        dq["unit"] = label
                        dq["system"] = UCUM_SYSTEM
                        dq["code"] = label
                    else:
                        # tablets are counts, not UCUM quantities
                        dq.pop("unit", None)
                        dq.pop("system", None)
                        dq.pop("code", None)
                dosage["dose"] = dq
                updated["dosage"] = dosage

    when_raw = call.data.get(ATTR_EFFECTIVE_DATETIME)
    if when_raw is not None:
        updated["effectiveDateTime"] = parse_effective(when_raw).isoformat()

    try:
        await client.async_update(resource_type, resource_id, updated)
    except MedplumError as err:
        raise HomeAssistantError(f"Medplum rejected the {action}: {err}") from err

    patient_conf = find_patient_conf(hass, patient_id)
    hass.bus.async_fire(
        "medplum_resource_updated",
        {
            "patient": patient_conf.get("name", patient_id),
            "resource_type": resource_type,
            "resource_id": resource_id,
            "action": action,
        },
    )
    _LOGGER.info(
        "%s %s/%s (patient %s)",
        "Soft-deleted" if action == ACTION_SOFT_DELETE else "Amended",
        resource_type,
        resource_id,
        patient_conf.get("name", patient_id),
    )
    if coordinator := runtime.get("coordinator"):
        await coordinator.async_request_refresh()


# ----------------------------------------------------------------------
# Target resolution (entity -> patient x medication)
# ----------------------------------------------------------------------
def resolve_target(
    hass: HomeAssistant, entity_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Map a picked log-button entity to (patient_conf, med_conf).

    Button entities encode the assignment in their unique_id
    (`{patient_id}_log_{med_key}`), created from the live catalog by
    button.py. Validation is therefore structural: an entity can only be
    picked if a matching button exists, and the button's patient and
    medication configuration come straight from entry data.
    """
    ent_reg = er.async_get(hass)
    entry_record = ent_reg.async_get(entity_id)
    if entry_record is None or entry_record.platform != DOMAIN:
        raise HomeAssistantError(
            f"'{entity_id}' is not a Medplum integration entity"
        )
    unique_id = entry_record.unique_id or ""
    if "_log_" not in unique_id:
        raise HomeAssistantError(
            f"'{entity_id}' is a Medplum entity but not a medication log button"
        )
    patient_id, _, med_key = unique_id.rpartition("_log_")
    if not patient_id or not med_key:
        raise HomeAssistantError(
            f"Could not decode medication log button '{entity_id}'"
        )

    # Find the owning entry's runtime (needed for med_config lookups that
    # apply per-patient dose overrides).
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if not runtime:
            continue
        for conf in entry.data.get(CONF_PATIENTS, []):
            if conf["id"] != patient_id:
                continue
            coordinator = runtime.get("coordinator")
            med_conf = coordinator.med_config(conf, med_key) if coordinator else None
            if med_conf is None:
                raise HomeAssistantError(
                    f"Medication '{med_key}' is no longer assigned to "
                    f"{conf.get('name', patient_id)}"
                )
            return conf, med_conf

    raise HomeAssistantError(
        f"Patient behind '{entity_id}' (id {patient_id}) is no longer connected"
    )


async def async_handle_log_medication(hass: HomeAssistant, call: ServiceCall) -> None:
    """Resolve the picked log-button entity, delegate to the shared path."""
    target = call.data[ATTR_TARGET]
    patient_conf, med_conf = resolve_target(hass, target)

    when = parse_effective(call.data.get(ATTR_EFFECTIVE_DATETIME))

    dose_value = call.data.get("dose_value")
    dose_unit = call.data.get("dose_unit")

    force_raw = call.data.get(ATTR_FORCE)
    force = force_raw is True or (
        isinstance(force_raw, str) and force_raw.lower() == "yes"
    )

    await log_medication_internal(
        hass, patient_conf, med_conf, when,
        force,
        float(dose_value) if dose_value is not None else None,
        dose_unit,
    )


# ----------------------------------------------------------------------
# Runtime lookup (defined by __init__; circular import avoided via late import)
# ----------------------------------------------------------------------
def _runtime_for_patient(hass: HomeAssistant, patient_id: str) -> dict[str, Any]:
    from . import DOMAIN as _DOMAIN  # noqa: F401

    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if not runtime:
            continue
        for conf in entry.data.get(CONF_PATIENTS, []):
            if conf["id"] == patient_id:
                return runtime
    raise HomeAssistantError(
        f"No loaded Medplum entry owns patient {patient_id}"
    )
