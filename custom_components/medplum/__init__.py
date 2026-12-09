"""The Medplum Home Assistant integration."""
from __future__ import annotations

import logging
import voluptuous as vol

from homeassistant.helpers import selector
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import MedplumClient, MedplumError
from .config_flow import effective_catalog
from .const import (
    ATTR_DEVICE_ID,
    ATTR_EFFECTIVE_DATETIME,
    ATTR_FORCE,
    ATTR_MEDICATION_KEY,
    CAT_DISPLAY,
    CAT_RXNORM,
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
        # -- Service registration -------------------------------------------
        # Temperature keeps its static schema from services.yaml.
        # log_medication is re-registered on EVERY entry setup so its
        # medication picker reflects the current catalog (defaults + custom).
        med_options: dict[str, str] = {}
        for e in hass.config_entries.async_entries(DOMAIN):
            for key, med in effective_catalog(e).items():
                if med.get(CAT_RXNORM):  # uncoded meds are never selectable
                    med_options.setdefault(key, med[CAT_DISPLAY])
    
        med_schema = vol.Schema(
            {
                vol.Required(ATTR_DEVICE_ID): selector.DeviceSelector(
                    selector.DeviceSelectorConfig(
                        filter=[selector.DeviceFilterEntry(integration=DOMAIN)]
                    )
                ),
                vol.Required(ATTR_MEDICATION_KEY): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=k, label=v)
                            for k, v in sorted(med_options.items())
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(ATTR_EFFECTIVE_DATETIME): selector.DateTimeSelector(),
                vol.Optional(ATTR_FORCE, default=False): selector.BooleanSelector(),
            }
        )
    
        async def _handle_temp(call):
            try:
                await svc.async_handle_log_temperature(hass, call)
            except Exception:
                _LOGGER.exception("log_temperature failed")
                raise
    
        async def _handle_med(call):
            try:
                await svc.async_handle_log_medication(hass, call)
            except Exception:
                _LOGGER.exception("log_medication failed")
                raise
    
        if not hass.services.has_service(DOMAIN, SERVICE_LOG_TEMPERATURE):
            hass.services.async_register(DOMAIN, SERVICE_LOG_TEMPERATURE, _handle_temp)
        hass.services.async_register(
            DOMAIN, SERVICE_LOG_MEDICATION, _handle_med, schema=med_schema
        )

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
