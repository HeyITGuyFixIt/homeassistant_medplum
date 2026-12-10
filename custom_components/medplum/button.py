"""Tap-to-log dose buttons: one per patient x assigned medication."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.config_entries import ConfigEntry
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_MEDICATIONS,
    CAT_DISPLAY,
    CAT_DOSE_TEXT,
    CAT_RXNORM,
    DOMAIN,
)
from .services import log_medication_internal

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create a log button for every patient's assigned medication."""
    from . import get_runtime  # late import avoids circularity

    runtime = get_runtime(hass, entry)
    coordinator = runtime["coordinator"]
    entities = []
    for patient_conf in entry.data.get("patients", []):
        for med in coordinator.assigned_meds(patient_conf):
            entities.append(MedicationLogButton(coordinator, patient_conf, med))
    async_add_entities(entities)


class MedicationLogButton(ButtonEntity):
    """Press = one dose of this patient's assigned medication.

    Everything is pre-encoded from the assignment: no fields, no keys to
    remember, no units to choose. Refusals raised by the shared write
    path surface in the UI (dashboard toast / automation trace), never
    silently.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:pill"

    def __init__(
        self, coordinator, patient_conf: dict[str, Any], med: dict[str, Any]
    ) -> None:
        self._coordinator = coordinator
        self._patient_conf = patient_conf
        self._med = med
        pid = patient_conf["id"]
        self._attr_unique_id = f"{pid}_log_{med['key']}"
        self._attr_name = f"Log {med[CAT_DISPLAY]}"
        self.entity_id = (
            f"button.{self._slug(patient_conf.get('name', pid))}_"
            f"log_{self._slug(med['key'])}"
        )

    @staticmethod
    def _slug(text: str) -> str:
        import re

        return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "med"

    @property
    def device_info(self):
        return {"identifiers": {(DOMAIN, self._patient_conf["id"])}}

    async def async_press(self) -> None:
        med = self._coordinator.assigned_meds(self._patient_conf).get(
            self._med["key"]
        ) or self._med
        await log_medication_internal(
            self.hass,
            self._patient_conf,
            med,
            dt_util.utcnow(),
            force=False,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        med = self._coordinator.assigned_meds(self._patient_conf).get(
            self._med["key"]
        ) or self._med
        return {
            "rxnorm": med.get(CAT_RXNORM),
            "dose_value": med.get("dose_value"),
            "dose_unit": med.get("dose_unit"),
            "patient_id": self._patient_conf["id"],
            "medication_key": med["key"],
        }
