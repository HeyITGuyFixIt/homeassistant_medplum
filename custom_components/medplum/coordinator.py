"""DataUpdateCoordinator: per-patient polling of Medplum."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    timedelta,
)

from homeassistant.const import UnitOfTemperature

from .api import MedplumClient, MedplumError
from .config_flow import effective_catalog
from .const import (
    ATTR_MEDICATIONS,
    CONF_EPISODE_GAP_H,
    CONF_FEVER_THRESHOLD,
    CONF_PATIENTS,
    CONF_TEMP_UNIT,
    DEFAULT_EPISODE_GAP_H,
    DEFAULT_FEVER_THRESHOLD,
    LOINC_BODY_TEMP,
    LOINC_SYSTEM,
    MAX_TEMPS_KEPT,
    MED_PAGE_SIZE,
    MED_WINDOW_DAYS,
    RXNORM_SYSTEM,
    SCAN_INTERVAL_MINUTES,
    TEMP_UNIT_SYSTEM,
)
from .icons import med_icon
from .models import (
    TempReading,
    derive_episodes,
    doses_in_window,
    hours_since_last,
    parse_administrations,
    parse_temperature_observations,
)

_LOGGER = logging.getLogger(__name__)


class MedplumDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls temperatures and medication administrations per patient.

    Medplum is the source of truth: everything here is derived state that
    rebuilds from the server. Entities are disposable; data is not.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: MedplumClient,
        entry: Any,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"Medplum ({entry.data['base_url']})",
            update_interval=timedelta(minutes=SCAN_INTERVAL_MINUTES),
            config_entry=entry,  # required by async_config_entry_first_refresh
        )
        self.client = client
        self.entry = entry

        # Resolved display unit: 'system' sentinel -> HA's configured unit;
        # otherwise the stored °C/°F value. Cached once per entry lifetime
        # (reload rebuilds the coordinator) so every entity agrees.
        stored = entry.data.get(CONF_TEMP_UNIT, TEMP_UNIT_SYSTEM)
        self.temp_display_unit = (
            hass.config.units.temperature_unit
            if stored == TEMP_UNIT_SYSTEM
            else stored
        )

        self.fever_threshold_c = float(
            entry.data.get(CONF_FEVER_THRESHOLD, DEFAULT_FEVER_THRESHOLD)
        )
        self.episode_gap_h = float(
            entry.data.get(CONF_EPISODE_GAP_H, DEFAULT_EPISODE_GAP_H)
        )
        self.catalog = effective_catalog(entry)

    # ------------------------------------------------------------------
    def patient_configs(self) -> list[dict[str, Any]]:
        return self.entry.data.get(CONF_PATIENTS, [])

    def assigned_meds(self, patient_conf: dict[str, Any]) -> list[dict[str, Any]]:
        """Merged (catalog + per-patient overrides) medication configs."""
        merged = []
        for m in patient_conf.get(ATTR_MEDICATIONS, []):
            base = self.catalog.get(m["key"])
            if base is None:
                _LOGGER.debug(
                    "Patient %s has assignment for unknown key %s (removed "
                    "from catalog?) — skipping",
                    patient_conf.get("name"),
                    m["key"],
                )
                continue
            conf = dict(base)
            conf.update({k: v for k, v in m.items() if v is not None})
            merged.append(conf)
        return merged

    # ------------------------------------------------------------------
    async def _async_update_data(self) -> dict[str, Any]:
        """Poll every connected patient. Partial failure degrades to
        per-patient error state rather than poisoning the whole refresh.
        """
        data: dict[str, Any] = {}
        now = self.hass.util_datetime() if hasattr(self.hass, "util_datetime") else None
        from homeassistant.util import dt as dt_util

        now = dt_util.utcnow()
        for patient_conf in self.patient_configs():
            pid = patient_conf["id"]
            try:
                data[pid] = await self._async_poll_patient(patient_conf, now)
            except MedplumError as err:
                _LOGGER.warning(
                    "Poll failed for patient %s: %s", patient_conf.get("name"), err
                )
                if pid in self.data:
                    data[pid] = self.data[pid]  # keep stale rather than unknown
                else:
                    data[pid] = {"error": str(err)}
        return data

    async def _async_poll_patient(
        self, patient_conf: dict[str, Any], now: datetime
    ) -> dict[str, Any]:
        pid = patient_conf["id"]

        # --- Temperatures: one query, newest 500 -----------------------
        temps_bundle = await self.client.async_search(
            "Observation",
            {
                "subject": f"Patient/{pid}",
                "code": f"{LOINC_SYSTEM}|{LOINC_BODY_TEMP}",
                "_count": str(MAX_TEMPS_KEPT),
                "_sort": "-date",
            },
        )
        temp_resources = [
            e.get("resource", {}) for e in temps_bundle if "resource" in e
        ]
        readings = parse_temperature_observations(temp_resources)
        episodes = derive_episodes(readings, self.fever_threshold_c, self.episode_gap_h)

        # --- Administrations: client-side 7d window --------------------
        # NOTE: no `date` search parameter — Medplum (as of this build)
        # returns HTTP 400 "Unknown search parameter: date" on
        # MedicationAdministration. Filter locally. Restore server-side
        # filtering only after verifying the parameter is indexed.
        window_start_dt = now - timedelta(days=MED_WINDOW_DAYS)
        doses_all: dict[str, list] = {}
        doses_24h: dict[str, list] = {}
        hours_since: dict[str, Any] = {}

        for med in self.assigned_meds(patient_conf):
            rxnorm = med["rxnorm"]
            if not rxnorm:
                continue
            admins_raw = await self.client.async_search(
                "MedicationAdministration",
                {
                    "subject": f"Patient/{pid}",
                    "code": f"{RXNORM_SYSTEM}|{rxnorm}",
                    "_count": str(MED_PAGE_SIZE),
                },
            )
            admin_resources = [
                e.get("resource", {}) for e in admins_raw if "resource" in e
            ]
            parsed = [
                d
                for d in parse_administrations(admin_resources)
                if d.when >= window_start_dt
            ]
            doses_all[med["key"]] = parsed
            doses_24h[med["key"]] = doses_in_window(parsed, rxnorm, now, 24.0)
            hours_since[med["key"]] = hours_since_last(parsed, rxnorm, now)

        latest = readings[-1] if readings else None
        return {
            "name": patient_conf.get("name", pid),
            "readings": readings,
            "latest": latest,
            "episodes": episodes,
            "doses_7d": doses_all,
            "doses_24h": doses_24h,
            "hours_since_last": hours_since,
        }

    # ------------------------------------------------------------------
    def patient_data(self, pid: str) -> dict[str, Any] | None:
        return (self.data or {}).get(pid)

    def med_config(self, patient_conf: dict[str, Any], key: str) -> dict[str, Any] | None:
        for med in self.assigned_meds(patient_conf):
            if med["key"] == key:
                return med
        return None

    def med_icon(self, med: dict[str, Any]) -> str:
        """Icon for a merged med config; defaults to mdi:medication."""
        return med_icon(med.get("formulation"))
