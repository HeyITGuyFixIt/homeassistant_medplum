"""Sensor entities: temperatures, episode ledger, dose guardrails."""
from __future__ import annotations

import logging
from typing import Any
from datetime import timedelta

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    ATTR_MEDICATIONS,
    CONF_PATIENTS,
    DOMAIN,
    MANUFACTURER,
    MED_WINDOW_DAYS,
)
from .coordinator import MedplumDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

MAX_EPISODE_ATTRIBUTES = 10  # recent episodes surfaced as attributes
MAX_DOSE_HISTORY = 50  # dose log attribute entries (mirrors temp history cap)


def _patient_device(patient_conf: dict[str, Any]) -> DeviceInfo:
    """Device per patient — the same identifier shape button.py uses."""
    return DeviceInfo(
        identifiers={(DOMAIN, patient_conf["id"])},
        name=patient_conf.get("name", patient_conf["id"]),
        manufacturer=MANUFACTURER,
        model="Medplum patient",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Build all sensor entities for this entry's connected patients."""
    from . import get_runtime

    runtime = get_runtime(hass, entry)
    coordinator: MedplumDataUpdateCoordinator = runtime["coordinator"]

    entities: list[SensorEntity] = []
    for patient_conf in entry.data.get(CONF_PATIENTS, []):
        pid = patient_conf["id"]
        data = coordinator.patient_data(pid) or {}
        entities.append(TemperatureSensor(coordinator, patient_conf))

        for med in coordinator.assigned_meds(patient_conf):
            entities.append(Doses24hSensor(coordinator, patient_conf, med))
            entities.append(HoursSinceDoseSensor(coordinator, patient_conf, med))

        if "episodes" in data or True:
            entities.append(EpisodeLedgerSensor(coordinator, patient_conf))

    async_add_entities(entities)


class MedplumPatientSensor(SensorEntity):
    """Base: coordinator-driven, attached to the patient's device.

    Subclasses inherit coordinator refresh via _attr_should_poll = False
    and async_update_coordinator listeners.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: MedplumDataUpdateCoordinator,
        patient_conf: dict[str, Any],
    ) -> None:
        self._coordinator = coordinator
        self._patient_conf = patient_conf
        self._pid = patient_conf["id"]
        self._attr_device_info = _patient_device(patient_conf)

    @property
    def available(self) -> bool:
        return (
            self._coordinator.last_update_success
            and self._coordinator.patient_data(self._pid) is not None
            and "error" not in (self._coordinator.patient_data(self._pid) or {})
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.async_add_listener(self.async_write_ha_state)
        )


class TemperatureSensor(MedplumPatientSensor):
    """Latest body temperature in the configured display unit.

    state_class: measurement feeds HA long-term statistics — the feature
    that motivated moving off input_number helpers. Storage on the FHIR
    server is always Celsius; the display unit is presentation-only.

    CAVEAT (README): switching the unit setting later starts a fresh
    statistics series. Pick once.
    """

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def name(self) -> str:
        return f"Temperature"
    
    @property
    def unique_id(self) -> str:
        return f"{self._pid}_temperature"

    @property
    def entity_picture(self):  # keep none
        return None

    @property
    def native_unit_of_measurement(self) -> str:
        return self._coordinator.temp_display_unit

    @property
    def native_value(self) -> float | None:
        data = self._coordinator.patient_data(self._pid) or {}
        latest = data.get("latest")
        if latest is None:
            return None
        if self.native_unit_of_measurement == UnitOfTemperature.CELSIUS:
            return round(latest.value_c, 2)
        return round(
            TemperatureConverter.convert(
                latest.value_c,
                UnitOfTemperature.CELSIUS,
                UnitOfTemperature.FAHRENHEIT,
            ),
            2,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self._coordinator.patient_data(self._pid) or {}
        latest = data.get("latest")
        readings = data.get("readings") or []

        # Compact per-reading history: newest last, capped to keep the
        # state machine record lean (HA records full attributes on every
        # state change — size matters here).
        history = [
            {
                "measured_at": r.when.isoformat(),
                f"temp_{self.native_unit_of_measurement}": round(
                    TemperatureConverter.convert(
                        r.value_c, UnitOfTemperature.CELSIUS,
                        self.native_unit_of_measurement,
                    )
                    , 2
                ),
                "temp_c": round(r.value_c, 2),
            }
            for r in readings[-50:]
        ]
        return {
            "measured_at": latest.when.isoformat() if latest else None,
            "observation_id": latest.observation_id if latest else None,
            "value_c": round(latest.value_c, 2) if latest else None,
            "reading_history": history,
        }


class Doses24hSensor(MedplumPatientSensor):
    """Doses of one medication in the trailing 24h — the guardrail readout.

    NO state_class: the value resets downward as doses age out, which is
    neither MEASUREMENT-appropriate (it's a derived count) nor TOTAL
    (resets on every dose's birthday). Statistics would corrupt; graphs,
    if ever wanted, should use the recorder/SQL, not stats.
    """

    def __init__(
        self,
        coordinator: MedplumDataUpdateCoordinator,
        patient_conf: dict[str, Any],
        med: dict[str, Any],
    ) -> None:
        super().__init__(coordinator, patient_conf)
        self._med = med
        self._attr_unique_id = f"{self._pid}_{med['key']}_doses_24h"
        self._attr_icon = coordinator.med_icon(med)

    @property
    def name(self) -> str:
        return f"{self._med['display']} doses (24h)"

    @property
    def native_value(self) -> int | None:
        data = self._coordinator.patient_data(self._pid) or {}
        doses = data.get("doses_24h", {}).get(self._med["key"])
        return len(doses) if doses is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self._coordinator.patient_data(self._pid) or {}
        doses = data.get("doses_24h", {}).get(self._med["key"], [])
        cap = self._med.get("max_doses_24h")

        # Dose log over the polled 7-day window, newest last — same
        # shape philosophy as TemperatureSensor.reading_history: capped
        # (states write full attributes on every change), machine
        # readable, newest at the end for Fluwy `last` filters.
        window_doses = data.get("doses_7d", {}).get(self._med["key"], [])
        dose_history = [
            {
                "given_at": d.when.isoformat(),
                "administration_id": d.administration_id,
                "dose_text": d.dose_text,
                "dose_value": d.dose_value,
                "dose_unit": d.dose_unit,
            }
            for d in window_doses[-MAX_DOSE_HISTORY:]
        ]

        return {
            "max_per_24h": cap,
            "cap_reached": bool(cap is not None and len(doses) >= cap),
            "last_dose": doses[-1].when.isoformat() if doses else None,
            "last_administration_id": doses[-1].administration_id if doses else None,
            "dose_history": dose_history,
        }


class HoursSinceDoseSensor(MedplumPatientSensor):
    """Hours since the last dose of one medication (alternating-schedule aid).

    NO state_class — see Doses24hSensor note; this value resets toward zero
    on every dose and TOTAL_INCREASING would corrupt statistics.
    """

    _attr_native_unit_of_measurement = "h"
    _attr_icon = "mdi:clock-outline"

    def __init__(
        self,
        coordinator: MedplumDataUpdateCoordinator,
        patient_conf: dict[str, Any],
        med: dict[str, Any],
    ) -> None:
        super().__init__(coordinator, patient_conf)
        self._med = med
        self._attr_unique_id = f"{self._pid}_{self._med['key']}_hours_since_dose"

    @property
    def name(self) -> str:
        return f"Hours since {self._med['display']}"

    @property
    def native_value(self) -> float | None:
        from homeassistant.util import dt as dt_util

        data = self._coordinator.patient_data(self._pid) or {}
        doses = data.get("doses_7d", {}).get(self._med["key"], [])
        if not doses:
            return None
        return round(
            (dt_util.utcnow() - doses[-1].when).total_seconds() / 3600.0, 1
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        from homeassistant.util import dt as dt_util

        data = self._coordinator.patient_data(self._pid) or {}
        doses = data.get("doses_7d", {}).get(self._med["key"], [])
        spacing = float(self._med.get("min_spacing_h", 4))
        cap = int(self._med.get("max_doses_24h", 5))
        count_24h = len(data.get("doses_24h", {}).get(self._med["key"], []))

        attrs: dict[str, Any] = {
            "medication": self._med["display"],
            "min_spacing_h": spacing,
            "max_doses_24h": cap,
            "doses_24h": count_24h,
            "doses_remaining_24h": max(cap - count_24h, 0),
            "prescribed_dose_value": self._med.get("dose_value"),
            "prescribed_dose_unit": self._med.get("dose_unit"),
        }

        if doses:
            elapsed_h = (dt_util.utcnow() - doses[-1].when).total_seconds() / 3600.0
            attrs["last_dose"] = doses[-1].when.isoformat()
            attrs["hours_since_last_dose"] = round(elapsed_h, 1)
            remaining = spacing - elapsed_h
            attrs["hours_until_next_dose_allowed"] = round(max(remaining, 0.0), 1)
            attrs["spacing_met"] = elapsed_h >= spacing
            attrs["next_dose_eligible_at"] = (
                doses[-1].when + timedelta(hours=spacing)
            ).isoformat()
        else:
            attrs["hours_until_next_dose_allowed"] = 0.0
            attrs["spacing_met"] = True

        return attrs


class EpisodeLedgerSensor(MedplumPatientSensor):
    """Diagnostic sensor: the recurring-fever payoff.

    State = total episodes within the polled window; attributes = the
    most recent episodes with start/end/peak/duration/readings. Peak and
    duration are in °C and hours regardless of the display unit — this is
    the clinical ledger, not the dashboard gauge.
    """

    _attr_entity_category = None

    @property
    def unique_id(self) -> str:
        return f"{self._pid}_fever_episodes"

    @property
    def icon(self) -> str:
        return "mdi:thermometer-alert"

    @property
    def name(self) -> str:
        return f"Fever episodes"

    @property
    def native_value(self) -> int | None:
        data = self._coordinator.patient_data(self._pid) or {}
        if "episodes" not in data:
            return None
        return len(data["episodes"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self._coordinator.patient_data(self._pid) or {}
        episodes = data.get("episodes", [])
        return {
            "threshold_c": self._coordinator.fever_threshold_c,
            "gap_hours": self._coordinator.episode_gap_h,
            "recent_episodes": [
                e.as_dict() for e in episodes[-MAX_EPISODE_ATTRIBUTES:]
            ],
        }
