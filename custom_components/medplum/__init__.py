# =============================================================================
# FILE: custom_components/medplum/__init__.py
# =============================================================================
"""The Medplum integration.

Entry lifecycle:
- runtime_data holds the coordinator (HA >= 2024.7 pattern).
- Options change -> update_listener -> full entry reload. Entities are
  rebuilt; state re-derives from the Medplum poll (FHIR server is the truth).
- Services are registered once per loaded entry and removed when the LAST
  entry unloads (ref-count in hass.data).

DO NOT monkeypatch core classes here (an earlier draft patched
ConfigEntry.async_get_options_flow — wrong and inert). The options flow is
wired by a @staticmethod async_get_options_flow on MedplumConfigFlow in
config_flow.py; see the errata note in that file's delivery message.
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import MedplumClient
from .const import (
    CONF_BASE_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
)
from .coordinator import MedplumCoordinator
from .services import async_register_services, async_unload_services

_PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    client = MedplumClient(
        async_get_clientsession(hass),  # NOT hass.helpers.* (removed long ago)
        entry.data[CONF_BASE_URL],
        entry.data[CONF_CLIENT_ID],
        entry.data[CONF_CLIENT_SECRET],
    )
    coordinator = MedplumCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()  # raises ConfigEntryNotReady -> retry ladder

    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    refs = hass.data.setdefault(DOMAIN, {}).get("service_refs", 0)
    hass.data[DOMAIN]["service_refs"] = refs + 1
    async_register_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)
    if unloaded:
        refs = hass.data.get(DOMAIN, {}).get("service_refs", 1) - 1
        hass.data.setdefault(DOMAIN, {})["service_refs"] = max(refs, 0)
        if refs <= 0:
            async_unload_services(hass)
    return unloaded


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
