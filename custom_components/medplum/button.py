"""Tap-to-log dose buttons: one per patient x assigned medication."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant, callback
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

    Attributes mirror the medication sensor's extended set (prescription
    details + live guardrail state) so dashboard cards can treat button
    and sensor uniformly, and refresh via the coordinator listener — a
    button does not update its attributes on its own.
    """

    _attr_has_entity_name = True

    def __init__(
        self, coordinator, patient_conf: dict[str, Any], med: dict[str, Any]
    ) -> None:
        self._coordinator = coordinator
        self._patient_conf = patient_conf
        self._med = med
        pid = patient_conf["id"]
        self._attr_unique_id = f"{pid}_log_{med['key']}"
        self._attr_name = f"Log {med[CAT_DISPLAY]}"
        self._attr_icon = coordinator.med_icon(med)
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

    async def async_added_to_hass(self) -> None:
        """Refresh attributes on every coordinator poll (buttons are static
        entities otherwise — without this the guardrail numbers freeze)."""
        self.async_on_remove(
            self._coordinator.async_add_listener(self.async_write_ha_state)
        )

    # async_press
    async def async_press(self) -> None:
        med = self._coordinator.med_config(self._patient_conf, self._med["key"]) or self._med
        await log_medication_internal(
            self.hass,
            self._patient_conf,
            med,
            dt_util.utcnow(),
            force=False,
        )

    # extra_state_attributes
    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        med = self._coordinator.med_config(self._patient_conf, self._med["key"]) or self._med
        data = self._coordinator.patient_data(self._patient_conf["id"]) or {}

        rxnorm = med.get(CAT_RXNORM)
        spacing = float(med.get("min_spacing_h", 4))
        cap = int(med.get("max_doses_24h", 5))
        count_24h = len(data.get("doses_24h", {}).get(med["key"], []))
        last = data.get("doses_7d", {}).get(med["key"], [])

        attrs: dict[str, Any] = {
            # prescription / identity (static-ish)
            "medication": med.get(CAT_DISPLAY),
            "rxnorm": rxnorm,
            "dose_text": med.get(CAT_DOSE_TEXT),
            "prescribed_dose_value": med.get("dose_value"),
            "prescribed_dose_unit": med.get("dose_unit"),
            "min_spacing_h": spacing,
            "max_doses_24h": cap,
            # live guardrail state (refreshes with coordinator)
            "doses_24h": count_24h,
            "doses_remaining_24h": max(cap - count_24h, 0),
            "patient_id": self._patient_conf["id"],
            "medication_key": med["key"],
        }

        if last:
            elapsed_h = (dt_util.utcnow() - last[-1].when).total_seconds() / 3600.0
            attrs["last_dose"] = last[-1].when.isoformat()
            attrs["hours_since_last_dose"] = round(elapsed_h, 1)
            remaining = spacing - elapsed_h
            attrs["hours_until_next_dose_allowed"] = round(max(remaining, 0.0), 1)
            attrs["spacing_met"] = elapsed_h >= spacing
            attrs["next_dose_eligible_at"] = (
                last[-1].when + timedelta(hours=spacing)
            ).isoformat()
            attrs["cap_reached"] = count_24h >= cap
        else:
            attrs["hours_until_next_dose_allowed"] = 0.0
            attrs["spacing_met"] = True
            attrs["cap_reached"] = False

        return attrs
