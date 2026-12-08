# =============================================================================
# FILE: custom_components/medplum/binary_sensor.py
# =============================================================================
"""Fever binary sensor: ON when last reading >= configured threshold."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MedplumCoordinator
from .sensor import MedplumBaseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: MedplumCoordinator = entry.runtime_data
    entities = []
    for patient_conf in entry.data.get("patients") or []:
        base = MedplumBaseEntity(
            coordinator,
            patient_conf["id"],
            "".join(c if c.isalnum() else "_" for c in (patient_conf.get("name") or patient_conf["id"]).lower()).strip("_"),
            patient_conf.get("name") or patient_conf["id"],
        )
        entities.append(FeverBinarySensor(base))
    async_add_entities(entities)


class FeverBinarySensor(CoordinatorEntity[MedplumCoordinator], BinarySensorEntity, MedplumBaseEntity):
    """ON = currently febrile (last reading at/above threshold)."""

    _attr_device_class = BinarySensorDeviceClass.HEAT
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, base: MedplumBaseEntity) -> None:
        CoordinatorEntity.__init__(self, base._coordinator)
        MedplumBaseEntity.__init__(
            self, base._coordinator, base._patient_id, base._slug, base._patient_name
        )
        self._attr_name = "Fever"
        self._attr_unique_id = f"{base._patient_id}_fever"
        self._attr_device_info = self._device()

    @property
    def is_on(self) -> bool | None:
        data = self._data
        if not data or data.last_temp is None:
            return None
        return data.last_temp >= self._threshold

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self._data:
            return {}
        attrs: dict[str, Any] = {"threshold_c": self._threshold}
        if self._data.last_temp_when:
            attrs["measured_at"] = self._data.last_temp_when.isoformat()
        return attrs
