"""Binary sensor: fever status per patient."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_PATIENTS, DOMAIN
from .sensor import MedplumPatientSensor, _patient_device


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    from . import get_runtime

    runtime = get_runtime(hass, entry)
    coordinator = runtime["coordinator"]
    async_add_entities(
        [
            FeverBinarySensor(coordinator, p)
            for p in entry.data.get(CONF_PATIENTS, [])
        ]
    )


class FeverBinarySensor(MedplumPatientSensor, BinarySensorEntity):
    """ON when the latest reading is at/above the configured threshold."""

    _attr_device_class = BinarySensorDeviceClass.HEAT

    def __init__(self, coordinator, patient_conf: dict[str, Any]) -> None:
        # Skip SensorEntity.__init__ chain misuse: BinarySensorEntity needs
        # no state_class; call MedplumPatientSensor init manually.
        MedplumPatientSensor.__init__(self, coordinator, patient_conf)

    @property
    def unique_id(self) -> str:
        return f"{self._pid}_fever"

    @property
    def name(self) -> str:
        return f"{self._patient_conf.get('name')} fever"

    @property
    def is_on(self) -> bool | None:
        data = self._coordinator.patient_data(self._pid) or {}
        latest = data.get("latest")
        if latest is None:
            return None
        return latest.value_c >= self._coordinator.fever_threshold_c
