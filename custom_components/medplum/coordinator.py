# =============================================================================
# FILE: custom_components/medplum/coordinator.py
# =============================================================================
"""Polling coordinator: one refresh pulls every connected patient's data.

Per patient per cycle:
  - Observations: LOINC 8310-5; re-sorted locally (do not trust _sort
    semantics across servers).
  - MedicationAdministrations per assigned med over a 7-day window (DEV from
    spec's 24 h: hours_since_last_dose needs history older than 24 h after a
    quiet day; 7 days at _count=100 is ample for household use).

Writes are pushed straight into Medplum by services, then the coordinator
is refreshed — this poll never writes.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import MedplumClient, MedplumError
from .const import (
    ASSIGN_KEY,
    ATTR_MEDICATIONS,
    ATTR_PATIENT_NAME,
    CAT_RXNORM,
    CONF_CATALOG,
    CONF_PATIENTS,
    CONF_SCAN_INTERVAL,
    DEFAULT_CATALOG,
    DEFAULT_EPISODE_GAP_H,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOINC_BODY_TEMP,
    LOINC_SYSTEM,
    LOGGER,
    MED_PAGE_SIZE,
    RXNORM_SYSTEM,
    CONF_TEMP_UNIT,
    TEMP_UNIT_SYSTEM
)
from .models import MedDose, PatientData, TempReading, parse_instant

MED_WINDOW_DAYS = 7


def effective_catalog_for_entry(entry_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """DEFAULT_CATALOG overlaid with the entry's custom delta.

    NOTE: duplicates the same helper in config_flow.py; consolidate into
    const.py or a helpers module during the first cleanup pass.
    """
    merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in DEFAULT_CATALOG.items()}
    for key, value in (entry_data.get(CONF_CATALOG) or {}).items():
        merged[key] = dict(value)
    return merged


class MedplumCoordinator(DataUpdateCoordinator[dict[str, PatientData]]):
    """data: patient_id -> PatientData for every connected patient."""

    def __init__(self, hass: HomeAssistant, entry, client: MedplumClient) -> None:
        # config_entry= is REQUIRED by async_config_entry_first_refresh on
        # HA >= 2024.9 (hard requirement on 2025.x cores). Do not drop it.
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=timedelta(seconds=scan_interval),
        )
        self.entry = entry
        self.client = client
        self.episode_gap_hours: float = DEFAULT_EPISODE_GAP_H
        self.temp_display_unit = (
            hass.config.units.temperature_unit
            if entry.data.get(CONF_TEMP_UNIT, TEMP_UNIT_SYSTEM) == TEMP_UNIT_SYSTEM
            else entry.data[CONF_TEMP_UNIT]
        )

    async def _async_update_data(self) -> dict[str, PatientData]:
        """Poll every connected patient. One patient's failure fails the
        cycle (coordinator surfaces UpdateFailed); acceptable for a family
        server — revisit only if you ever connect flaky remote projects."""
        data: dict[str, PatientData] = {}
        for patient_conf in self.entry.data.get(CONF_PATIENTS) or []:
            pid = patient_conf["id"]
            # Let MedplumError propagate -> UpdateFailed -> retry ladder.
            data[pid] = await self._async_poll_patient(patient_conf)
        return data

    async def _async_poll_patient(self, conf: dict[str, Any]) -> PatientData:
        pid = conf["id"]
        data = PatientData(patient_id=pid, name=conf.get(ATTR_PATIENT_NAME, pid))

        # --- Observations (temperature) -------------------------------------
        observations = await self.client.async_search(
            "Observation",
            {
                "subject": f"Patient/{pid}",
                "code": f"{LOINC_SYSTEM}|{LOINC_BODY_TEMP}",
                "_count": "500",
            },
        )
        readings: list[TempReading] = []
        for obs in observations:
            when = parse_instant(obs.get("effectiveDateTime"))
            value = (obs.get("valueQuantity") or {}).get("value")
            if when is None or value is None:
                continue
            readings.append(TempReading(when=when, value=float(value)))
        readings.sort(key=lambda r: r.when)
        data.readings = readings

        # --- MedicationAdministrations per assigned med ---------------------
        catalog = effective_catalog_for_entry(self.entry.data)
        window_start_dt = dt_util.utcnow() - timedelta(days=MED_WINDOW_DAYS)
        for assignment in conf.get(ATTR_MEDICATIONS) or []:
            key = assignment[ASSIGN_KEY]
            rxnorm = catalog.get(key, {}).get(CAT_RXNORM)
            if not rxnorm:
                data.doses[key] = []
                continue
            admins = [
                a
                for a in await self.client.async_search(
                    "MedicationAdministration",
                    {
                        "subject": f"Patient/{pid}",
                        "code": f"{RXNORM_SYSTEM}|{rxnorm}",
                        "_count": str(MED_PAGE_SIZE),
                    },
                )
                if (when := parse_instant(a.get("effectiveDateTime")))
                and when >= window_start_dt
            ]
            doses: list[MedDose] = []
            for admin in admins:
                if admin.get("status") == "entered-in-error":
                    continue
                when = parse_instant(admin.get("effectiveDateTime"))
                if when is not None:
                    doses.append(MedDose(when=when))
            doses.sort(key=lambda d: d.when, reverse=True)  # newest first
            data.doses[key] = doses

        return data

