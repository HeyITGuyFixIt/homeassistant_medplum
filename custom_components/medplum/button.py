"""Tap-to-log dose buttons: one per patient x assigned medication."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.config_entries import ConfigEntry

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
        self._attr_extra_state_attributes = {
            "rxnorm": med.get(CAT_RXNORM),
            "dose_text": med.get(CAT_DOSE_TEXT),
            "patient_id": pid,
            "medication_key": med["key"],
        }

    @staticmethod
    def _slug(text: str) -> str:
        import re

        return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "med"

    @property
    def device_info(self):
        return {"identifiers": {(DOMAIN, self._patient_conf["id"])}}

    async def async_press(self) -> None:
        from homeassistant.util import dt as dt_util

        await log_medication_internal(
            self.hass,
            self._patient_conf,
            self._med,
            dt_util.utcnow(),
            force=False,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "dose_value": self._med.get("dose_value"),
            "dose_unit": self._med.get("dose_unit"),
            "dose_source": (
                "patient_stored" if self._med.get("dose_value") is not None
                else "catalog_default"
            ),
        }
