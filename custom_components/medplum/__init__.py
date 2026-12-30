"""The Medplum Home Assistant integration."""
from __future__ import annotations

import logging
import voluptuous as vol

from homeassistant.helpers import selector
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import device_registry as dr

from .api import MedplumClient, MedplumError
from .const import (
    ATTR_CATALOG,
    ATTR_DEVICE_ID,
    ATTR_EFFECTIVE_DATETIME,
    ATTR_FORCE,
    ATTR_TARGET,
    CAT_KEY,
    CONF_BASE_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_PATIENTS,
    DEFAULT_CATALOG,
    DOMAIN,
    SERVICE_LOG_MEDICATION,
    SERVICE_LOG_TEMPERATURE,
    SERVICE_UPDATE_RESOURCE,
    ATTR_RESOURCE_TYPE,
    ATTR_RESOURCE_ID,
    ATTR_ACTION,
    ATTR_VALUE,
    ATTR_DOSE_VALUE,
    ATTR_DOSE_UNIT,
)
from .coordinator import MedplumDataUpdateCoordinator
from . import services as svc

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ("sensor", "binary_sensor", "button")


def get_runtime(hass: HomeAssistant, entry: ConfigEntry) -> dict:
    """Runtime for one entry (coordinator + client). Platform helper."""
    return hass.data[DOMAIN][entry.entry_id]


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate pre-1.2.0 entries to the unified in-entry catalog.

    Pre-1.2.0 shape: built-in meds came from DEFAULT_CATALOG and only
    user additions lived in custom_catalog. New shape: one catalog list
    in entry data, seeded from DEFAULT_CATALOG; user entries win on
    key collisions (their copies were the live truth).

    The merge is IDEMPOTENT: existing catalog entries are never removed
    or overwritten by the seed — the seed only fills gaps. An earlier
    version of this migration rebuilt the catalog from
    DEFAULT_CATALOG + custom_catalog on every invocation; because
    minor_version was not persisted, a later invocation saw an empty
    custom_catalog and silently wiped all manually added medications.
    Merging into the current catalog makes a re-run a no-op.
    """
    version = entry.version
    minor = getattr(entry, "minor_version", 1)

    if version > 1:
        # Downgrade from a future major: unsupported
        return False

    if minor >= 3:
        return True

    data = {**entry.data}

    if minor < 3:
        custom = list(data.get("custom_catalog") or [])
        current: dict[str, dict] = {
            c[CAT_KEY]: dict(c) for c in data.get(ATTR_CATALOG) or []
        }
        # Seed fills gaps only; existing entries (including user-added
        # meds and any edits to the seeded two) always win.
        for c in DEFAULT_CATALOG:
            current.setdefault(c[CAT_KEY], dict(c))
        for c in custom:
            current[c[CAT_KEY]] = dict(c)
        data[ATTR_CATALOG] = list(current.values())
        data.pop("custom_catalog", None)

        # Persist the new minor version explicitly; without this the
        # migration re-runs on every setup/reload (see docstring).
        hass.config_entries.async_update_entry(
            entry, data=data, minor_version=3
        )
        _LOGGER.info(
            "Migrated Medplum entry %s to unified medication catalog "
            "(%d entries)", entry.title, len(current),
        )

    return True


def prune_stale_assignments(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop patient medication assignments whose key left the catalog.

    Stale assignments previously deadlocked the edit-patient flow: the
    edit form pre-checked the ghost keys as defaults, and multi-select
    validation rejected them on every save ("value must be one of [...]")
    — a state no amount of UI interaction could clear. Self-healing here
    keeps entry data consistent: assignments are derived state; the
    catalog is the source of truth.
    """
    catalog_keys = {
        c[CAT_KEY] for c in entry.data.get(ATTR_CATALOG) or []
    }
    patients = entry.data.get(CONF_PATIENTS, [])
    changed = False
    new_patients = []
    for p in patients:
        meds = p.get("medications") or []
        kept = [m for m in meds if m.get("key") in catalog_keys]
        if len(kept) != len(meds):
            changed = True
            q = dict(p)
            q["medications"] = kept
            new_patients.append(q)
            removed = sorted(m.get("key") for m in meds if m not in kept)
            _LOGGER.info(
                "Pruned stale medication assignment(s) %s from patient %s "
                "(no longer in catalog)", ", ".join(removed),
                p.get("name", p.get("id")),
            )
        else:
            new_patients.append(p)
    if changed:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PATIENTS: new_patients}
        )


def prune_disconnected_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove device-registry devices for patients no longer connected.

    The registry is persistent: disconnecting a patient (rediscover
    uncheck) stops entities from being recreated on reload, but the
    stale device and its entities linger as 'unavailable' forever unless
    something removes them. Runs on every entry setup, so it also heals
    any orphan left by older versions.

    Iterates this entry's devices via async_entries_for_config_entry;
    reading the registry.devices mapping and DeviceEntry.config_entries
    are deprecated in Home Assistant (broken in 2027.9 / 2027.10).
    """
    registry = dr.async_get(hass)
    connected = {p["id"] for p in entry.data.get(CONF_PATIENTS, [])}
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        for domain, pid in device.identifiers:
            if domain == DOMAIN and pid not in connected:
                registry.async_remove_device(device.id)
                _LOGGER.info(
                    "Removed device for disconnected patient %s (entry %s)",
                    pid, entry.title,
                )
                break


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry
) -> bool:
    """Allow GUI deletion ONLY for orphaned patient devices.

    A connected patient's device cannot be deleted from the device page -
    that's what Disconnect (rediscover uncheck) is for; deleting a live
    device would just orphan its data path. Orphans (patient no longer in
    CONF_PATIENTS) are deletable, and async_setup_entry would prune them
    anyway.
    """
    connected = {
        p["id"] for p in config_entry.data.get(CONF_PATIENTS, [])
    }
    for domain, pid in device_entry.identifiers:
        if domain == DOMAIN:
            return pid not in connected
    return False


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one Medplum server (one entry per server/project)."""
    hass.data.setdefault(DOMAIN, {})

    # Self-heal any assignments referencing keys removed from the catalog
    # (see prune_stale_assignments — prevents the edit-flow deadlock).
    prune_stale_assignments(hass, entry)

    # Drop registry leftovers for patients disconnected since last setup
    # (device registry is persistent; nothing else cleans these up).
    prune_disconnected_devices(hass, entry)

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

    # -- Service registration --------------------------------------------
    # Rebuilt on EVERY entry setup. log_medication targets a picked
    # medication log-button entity, so the schema itself is static — but
    # re-registering keeps both services in sync with any future
    # schema-driven behavior, and is harmless. The dynamic catalog lives
    # in the button entities themselves; nothing here enumerates meds.
    med_schema = vol.Schema(
        {
            vol.Required(ATTR_TARGET): str,
            # UI may send explicit null for untouched optional fields;
            # vol.Any(None, ...) accepts both absent and null.
            vol.Optional("dose_value"): vol.Any(
                None,
                selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0.01, max=60, step=0.01)
                ),
            ),
            vol.Optional("dose_unit"): vol.Any(
                None,
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value="ml", label="mL (milliliters)"),
                            selector.SelectOptionDict(value="mg", label="mg (milligrams)"),
                            selector.SelectOptionDict(value="tab", label="Tablet(s)"),
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            ),
            vol.Optional(ATTR_EFFECTIVE_DATETIME): vol.Any(
                None, selector.DateTimeSelector()
            ),
            # Dropdown sends "yes"/"no" strings; automations may still send true/false
            vol.Optional(ATTR_FORCE): vol.Any(
                None, True, False, "yes", "no", "true", "false"
            ),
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

    update_schema = vol.Schema(
        {
            vol.Required(ATTR_DEVICE_ID): str,
            vol.Required(ATTR_RESOURCE_TYPE): vol.In(
                ("Observation", "MedicationAdministration")
            ),
            vol.Required(ATTR_RESOURCE_ID): str,
            vol.Optional(ATTR_ACTION): vol.Any(None, "amend", "soft_delete"),
            vol.Optional(ATTR_VALUE): vol.Any(None, float, int),
            vol.Optional(ATTR_DOSE_VALUE): vol.Any(None, float, int),
            vol.Optional(ATTR_DOSE_UNIT): vol.Any(None, "ml", "mg", "tab"),
            vol.Optional(ATTR_EFFECTIVE_DATETIME): vol.Any(
                None, selector.DateTimeSelector()
            ),
        }
    )

    async def _handle_update(call):
        try:
            await svc.async_handle_update_resource(hass, call)
        except Exception:
            _LOGGER.exception("update_resource failed")
            raise

    hass.services.async_register(DOMAIN, SERVICE_LOG_TEMPERATURE, _handle_temp)
    hass.services.async_register(
        DOMAIN, SERVICE_LOG_MEDICATION, _handle_med, schema=med_schema
    )
    hass.services.async_register(
        DOMAIN, SERVICE_UPDATE_RESOURCE, _handle_update, schema=update_schema
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload an entry; services persist while any entry remains loaded."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.config_entries.async_entries(DOMAIN):
            for name in (SERVICE_LOG_TEMPERATURE, SERVICE_LOG_MEDICATION, SERVICE_UPDATE_RESOURCE):
                hass.services.async_remove(DOMAIN, name)
    return unload_ok
