# =============================================================================
# FILE: custom_components/medplum/sensor.py
# =============================================================================
"""Sensor entities: one set per connected patient, plus per assigned med.

Entity inventory (spec section 6):
  temperature            measurement-class; LTS statistics + native graphs
  temp_max_24h           rolling peak
  fever_episodes         diagnostic; attributes carry the episode ledger
  {med}_doses_24h        guardrail counter per assigned med
  {med}_hours_since_dose spacing tracker per assigned med

All read from coordinator data only; no direct API calls. Unavailable until
the first successful poll (standard coordinator-entity behavior).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    ATTR_MEDICATIONS,
    CONF_EPISODE_GAP_H,
    CONF_FEVER_THRESHOLD,
    DEFAULT_EPISODE_GAP_H,
    DEFAULT_FEVER_THRESHOLD_C,
    DOMAIN,
)
from .coordinator import MedplumCoordinator
from .models import PatientData


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create entities from STATIC config. Dynamic re-adds happen on entry
    reload (options change), not on poll — polls only update state."""
    coordinator: MedplumCoordinator = entry.runtime_data
    entities: list[SensorEntity] = []

    for patient_conf in entry.data.get("patients") or []:
        pid = patient_conf["id"]
        slug = _slug(patient_conf.get("name") or pid)
        base = MedplumBaseEntity(coordinator, pid, slug, patient_conf.get("name") or pid)
        entities.extend(
            [
                TemperatureSensor(base),
                MaxTemp24hSensor(base),
                FeverEpisodesSensor(base),
            ]
        )
        for assignment in patient_conf.get(ATTR_MEDICATIONS) or []:
            med_slug = _slug(assignment["key"])
            entities.append(MedDoses24hSensor(base, assignment["key"], med_slug))
            entities.append(HoursSinceDoseSensor(base, assignment["key"], med_slug))

    async_add_entities(entities)


class MedplumBaseEntity:
    """Shared resolution helpers (composition, not inheritance: HA entities
   multiple-inherit CoordinatorEntity + SensorEntity below; a mixin keeps the
    MRO flat)."""

    def __init__(
        self, coordinator: MedplumCoordinator, patient_id: str, slug: str, name: str
    ) -> None:
        self._coordinator = coordinator
        self._patient_id = patient_id
        self._slug = slug
        self._patient_name = name

    @property
    def _data(self) -> PatientData | None:
        return self._coordinator.data.get(self._patient_id)

    @property
    def _threshold(self) -> float:
        return self._coordinator.entry.options.get(
            CONF_FEVER_THRESHOLD, DEFAULT_FEVER_THRESHOLD_C
        )

    @property
    def _gap_hours(self) -> float:
        return self._coordinator.entry.options.get(
            CONF_EPISODE_GAP_H, DEFAULT_EPISODE_GAP_H
        )

    def _device(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._patient_id)},
            name=self._patient_name,
            manufacturer="Medplum",
            model="FHIR Patient",
        )


class MedplumSensor(CoordinatorEntity[MedplumCoordinator], SensorEntity, MedplumBaseEntity):
    """Root for all Medplum sensors attached to one patient device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, base: MedplumBaseEntity, name: str, unique_suffix: str
    ) -> None:
        CoordinatorEntity.__init__(self, base._coordinator)
        MedplumBaseEntity.__init__(
            self, base._coordinator, base._patient_id, base._slug, base._patient_name
        )
        self._attr_name = name
        self._attr_unique_id = f"{base._patient_id}_{unique_suffix}"
        self._attr_device_info = self._device()
        self._attr_translation_placeholders = {"patient": base._patient_name}


class TemperatureSensor(MedplumSensor):
    """Last body-temperature reading. state_class=measurement unlocks
    long-term statistics: the whole point vs. input_number."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "°C"
    _attr_suggested_display_precision = 1

    def __init__(self, base: MedplumBaseEntity) -> None:
        super().__init__(base, "Temperature", "temperature")

    @property
    def native_value(self) -> float | None:
        return self._data.last_temp if self._data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self._data or not self._data.last_temp_when:
            return {}
        return {"measured_at": self._data.last_temp_when.isoformat()}


class MaxTemp24hSensor(MedplumSensor):
    """Peak temperature across the rolling 24 h window."""

    _attr_native_unit_of_measurement = "°C"
    _attr_suggested_display_precision = 1

    def __init__(self, base: MedplumBaseEntity) -> None:
        super().__init__(base, "Max temperature 24h", "temp_max_24h")

    @property
    def native_value(self) -> float | None:
        if not self._data:
            return None
        from homeassistant.util import dt as dt_util

        return self._data.max_temp_since(dt_util.utcnow() - timedelta(hours=24))


class FeverEpisodesSensor(MedplumSensor):
    """Diagnostic sensor: count of derived episodes; ledger in attributes."""

    _attr_icon = "mdi:thermometer-alert"

    def __init__(self, base: MedplumBaseEntity) -> None:
        super().__init__(base, "Fever episodes", "fever_episodes")

    @property
    def native_value(self) -> int:
        if not self._data:
            return 0
        from homeassistant.util import dt as dt_util

        ledger = self._data.episode_ledger(
            self._threshold, self._gap_hours, dt_util.utcnow()
        )
        return len(ledger)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self._data:
            return {}
        from homeassistant.util import dt as dt_util

        return {
            "threshold_c": self._threshold,
            "gap_hours": self._gap_hours,
            "episodes": self._data.episode_ledger(
                self._threshold, self._gap_hours, dt_util.utcnow()
            ),
        }


class MedDoses24hSensor(MedplumSensor):
    """Doses in the last 24 h for one assigned medication."""

    def __init__(self, base: MedplumBaseEntity, med_key: str, med_slug: str) -> None:
        super().__init__(base, f"{med_key.replace('_', ' ')} doses 24h", f"{med_slug}_doses_24h")
        self._med_key = med_key

    @property
    def native_value(self) -> int:
        if not self._data:
            return 0
        from homeassistant.util import dt as dt_util

        return self._data.dose_count_since(
            self._med_key, dt_util.utcnow() - timedelta(hours=24)
        )


class HoursSinceDoseSensor(MedplumSensor):
    """Hours since the last administration of one assigned medication."""

    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING  # restarts on each dose; use raw attribute if you graph it

    def __init__(self, base: MedplumBaseEntity, med_key: str, med_slug: str) -> None:
        super().__init__(
            base, f"{med_key.replace('_', ' ')} hours since dose", f"{med_slug}_hours_since"
        )
        self._med_key = med_key

    @property
    def native_value(self) -> float | None:
        if not self._data:
            return None
        from homeassistant.util import dt as dt_util

        return round(
            self._data.hours_since_last_dose(self._med_key, dt_util.utcnow()) or 0.0, 2
        )

