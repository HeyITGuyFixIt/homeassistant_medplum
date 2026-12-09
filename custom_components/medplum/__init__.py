"""The Medplum Home Assistant integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import MedplumClient, MedplumError
from .const import (
    CONF_BASE_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    SERVICE_LOG_MEDICATION,
    SERVICE_LOG_TEMPERATURE,
)
from .coordinator import MedplumDataUpdateCoordinator
from . import services as svc

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ("sensor", "binary_sensor", "button")


def get_runtime(hass: HomeAssistant, entry: ConfigEntry) -> dict:
    """Runtime for one entry (coordinator + client). Platform helper."""
    return hass.data[DOMAIN][entry.entry_id]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one Medplum server (one entry per server/project)."""
    hass.data.setdefault(DOMAIN, {})

    client = MedplumClient(
        entry.data[CONF_BASE_URL],
        entry.data[CONF_CLIENT_ID],
        entry.data[CONF_CLIENT_SECRET],
        async_get_clientsession(hass),
    )
    coordinator = MedplumDataUpdateCoordinator(hass, client, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = {"client": client, "coordinator": coordinator}

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not hass.services.has_service(DOMAIN, SERVICE_LOG_TEMPERATURE):
        async def _handle_temp(call):
            try:
                await svc.async_handle_log_temperature(hass, call)
            except Exception:
                _LOGGER.exception("log_temperature failed")
                raise

        async def _handle_med(call):
            try:
                await svc.async_handle_log_medication(hass, call)
                raise
            except Exception:
                _LOGGER.exception("log_medication failed")
                raise

        hass.services.async_register(DOMAIN, SERVICE_LOG_TEMPERATURE, _handle_temp)
        hass.services.async_register(DOMAIN, SERVICE_LOG_MEDICATION, _handle_med)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload an entry; services persist while any entry remains loaded."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.config_entries.async_entries(DOMAIN):
            for name in (SERVICE_LOG_TEMPERATURE, SERVICE_LOG_MEDICATION):
                hass.services.async_remove(DOMAIN, name)
    return unload_ok
