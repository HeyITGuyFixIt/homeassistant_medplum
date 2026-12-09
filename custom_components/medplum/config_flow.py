# =============================================================================
# FILE: custom_components/medplum/config_flow.py
# =============================================================================
"""Config flow and options flow for the Medplum integration.

Setup flow (3 stages, spec section 4):
  server   -> validate base URL + client credentials against the live server
  patients -> opt-in discovery: multi-select of Patient resources (nothing
              connects unless checked)
  patient  -> sequential, once per selected patient: display name,
              medication assignment (catalog defaults copied onto each
              assignment), optional HA user link

Options flow (MenuFlow):
  rediscover        -> re-run discovery; connected pre-checked
  edit_patient      -> pick, then edit name/meds/user link
  manage_medications-> add / remove custom catalog entries
  settings          -> fever threshold, poll interval, episode gap

Storage notes (deliberate decisions, keep in mind when extending):
- entry.data[CONF_CATALOG] holds ONLY custom entries (delta over
  DEFAULT_CATALOG in const.py). Effective catalog = defaults merged with
  customs. This way a component update that fixes a default (e.g. the
  ibuprofen RxCUI once verified) propagates to existing entries.
- Per-assignment overrides land in entry data with catalog defaults at
  assignment time; flow-level editing of the overrides is deferred (the
  data shape fully supports it — see models/coordinator chunk).
- Options (fever_threshold, scan_interval, episode_gap_hours) live in
  entry.options, merged over defaults at read time.
"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import MedplumAuthError, MedplumClient, MedplumError
from .const import (
    ASSIGN_DOSE_TEXT,
    ASSIGN_KEY,
    ASSIGN_MAX_DOSES_24H,
    ASSIGN_SPACING_H,
    ATTR_MEDICATIONS,
    ATTR_PATIENT_NAME,
    ATTR_USER_ID,
    CAT_DOSE_TEXT,
    CAT_DISPLAY,
    CAT_MAX_DOSES_24H,
    CAT_RXNORM,
    CAT_SPACING_H,
    CONF_BASE_URL,
    CONF_CATALOG,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_EPISODE_GAP_H,
    CONF_FEVER_THRESHOLD,
    CONF_PATIENTS,
    CONF_SCAN_INTERVAL,
    DEFAULT_CATALOG,
    DEFAULT_EPISODE_GAP_H,
    DEFAULT_FEVER_THRESHOLD_C,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

_USER_NONE = ""


def patient_label(resource: dict[str, Any]) -> str:
    """Human label for a FHIR Patient resource: 'Given Family (YYYY-MM-DD)'."""
    parts: list[str] = []
    names = resource.get("name") or []
    if names:
        nm = names[0]
        given = " ".join(nm.get("given") or [])
        full = f"{given} {nm.get('family') or ''}".strip()
        if full:
            parts.append(full)
    if not parts:
        parts.append(resource.get("id", "unnamed"))
    birth = resource.get("birthDate")
    return parts[0]


def effective_catalog(entry_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """DEFAULT_CATALOG overlaid with this entry's custom entries."""
    merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in DEFAULT_CATALOG.items()}
    for key, value in (entry_data.get(CONF_CATALOG) or {}).items():
        merged[key] = dict(value)
    return merged


def assignable_medications(catalog: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Multiselect options: catalog keys with a verified RxNorm code only."""
    return {
        key: entry[CAT_DISPLAY]
        for key, entry in sorted(catalog.items())
        if entry.get(CAT_RXNORM)
    }


def build_assignments(
    selected_keys: list[str], catalog: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Copy catalog defaults into per-patient assignment records."""
    return [
        {
            ASSIGN_KEY: key,
            ASSIGN_DOSE_TEXT: catalog[key][CAT_DOSE_TEXT],
            ASSIGN_MAX_DOSES_24H: catalog[key][CAT_MAX_DOSES_24H],
            ASSIGN_SPACING_H: catalog[key][CAT_SPACING_H],
        }
        for key in sorted(selected_keys)
    ]


def _user_options(hass: HomeAssistant) -> dict[str, str]:
    """HA user choices for the optional patient link (called from flows)."""
    return {_USER_NONE: "(no link)"}


async def _async_user_options(hass: HomeAssistant) -> dict[str, str]:
    """HA user choices, resolved asynchronously. Presentation-level only."""
    options = {_USER_NONE: "(no link)"}
    try:
        users_by_method = (
          hass.auth.async_get_users
          if hasattr(hass.auth, "async_get_users")
          else hass.auth.async_list_users
        )
        users = await users_by_method()
        for user in users:
            options[user.id] = user.name or user.id[:8]
    except Exception:  # noqa: BLE001 - non-fatal convenience field
        _LOGGER.debug("Could not list HA users for patient link dropdown")
    return options


SERVER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_BASE_URL): str,
        vol.Required(CONF_CLIENT_ID): str,
        vol.Required(CONF_CLIENT_SECRET): str,
    }
)

SETTINGS_SCHEMA = vol.Schema(
    {
        vol.Required(
            CONF_FEVER_THRESHOLD, default=DEFAULT_FEVER_THRESHOLD_C
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=35.0, max=42.0, step=0.1)
        ),
        vol.Required(
            CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=60, max=3600, step=30)
        ),
        vol.Required(
            CONF_EPISODE_GAP_H, default=DEFAULT_EPISODE_GAP_H
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=6.0, max=72.0, step=1.0)
        ),
    }
)


class MedplumConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the Medplum setup flow. Multiple entries are allowed (one per
    Medplum project credential), keyed by base_url|client_id."""

    VERSION = 1

    def __init__(self) -> None:
        self._server: dict[str, Any] = {}
        self._discovered: dict[str, str] = {}   # patient id -> label
        self._selected_ids: list[str] = []
        self._patient_queue: list[str] = []
        self._configured: list[dict[str, Any]] = []
        self._dob_by_id: dict[str, str] = {}

    # ------------------------------------------------------------------ setup
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Entry point HA calls first; delegates to the server step."""
        return await self.async_step_server(user_input)
    
    async def async_step_server(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1: server + credentials, validated live."""
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(
                f"{user_input[CONF_BASE_URL]}|{user_input[CONF_CLIENT_ID]}"
            )
            self._abort_if_unique_id_configured()
            session = async_get_clientsession(self.hass)
            client = MedplumClient(
                session,
                user_input[CONF_BASE_URL],
                user_input[CONF_CLIENT_ID],
                user_input[CONF_CLIENT_SECRET],
            )
            try:
                await client.async_get_access_token()
                patients = await client.async_get_patients()
            except MedplumAuthError as err:
                _LOGGER.warning("Medplum auth check failed: %s", err)
                errors["base"] = "invalid_auth"
            except MedplumError as err:
                _LOGGER.warning("Medplum connection check failed: %s", err)
                errors["base"] = "cannot_connect"
            else:
                if not patients:
                    errors["base"] = "no_patients"
                else:
                    self._server = dict(user_input)
                    self._discovered = {
                        p["id"]: patient_label(p) for p in patients
                    }
                    self._dob_by_id = {
                        p["id"]: p.get("birthDate") for p in patients
                    }
                    return await self.async_step_patients()

        return self.async_show_form(step_id="server", data_schema=SERVER_SCHEMA, errors=errors)

    async def async_step_patients(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2: opt-in patient selection. Nothing connects by default."""
        if user_input is not None:
            self._selected_ids = list(user_input.get(CONF_PATIENTS) or [])
            if not self._selected_ids:
                # Opt-in enforced: fall through to creation with zero
                # patients; they can be connected later via options.
                return self._async_finish_setup()
            self._patient_queue = list(self._selected_ids)
            return await self._async_show_patient_step()

        return self.async_show_form(
            step_id="patients",
            data_schema=vol.Schema(
                {vol.Optional(CONF_PATIENTS): multi_select(self._discovered)}
            ),
            description_placeholders={"count": str(len(self._discovered))},
        )

    async def _async_show_patient_step(self, errors: dict[str, str] | None = None) -> FlowResult:
        pid = self._patient_queue[0]
        self._current_pid = pid
        label = self._discovered.get(pid, pid)
        catalog = effective_catalog(self._server)  # customs empty at setup
        meds = assignable_medications(catalog)
        users = await _async_user_options(self.hass)
        return self.async_show_form(
            step_id="patient",
            data_schema=vol.Schema(
                {
                    vol.Optional(ATTR_PATIENT_NAME, default=label): str,
                    vol.Optional(ATTR_MEDICATIONS): multi_select(meds),
                    vol.Optional(ATTR_USER_ID, default=_USER_NONE): vol.In(users),
                }
            ),
            errors=errors or {},
            description_placeholders={
              "patient_name": label,
              "patient_dob": self._dob_by_id.get(pid) or "unknown",
            },
        )

    async def async_step_patient(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 3 (repeats): configure one selected patient."""
        if user_input is not None:
            pid = self._current_pid
            catalog = effective_catalog(self._server)
            selected = list(user_input.get(ATTR_MEDICATIONS) or [])
            for key in selected:
                if not catalog.get(key, {}).get(CAT_RXNORM):
                    # Defensive: multiselect already filters, but a stale
                    # browser tab could submit removed/uncoded entries.
                    return await self._async_show_patient_step(
                        {"base": "empty_rxnorm"}
                    )
            self._configured.append(
                {
                    "id": pid,
                    ATTR_PATIENT_NAME: user_input.get(ATTR_PATIENT_NAME)
                    or self._discovered.get(pid, pid),
                    ATTR_USER_ID: user_input.get(ATTR_USER_ID) or None,
                    ATTR_MEDICATIONS: build_assignments(selected, catalog),
                }
            )
            self._patient_queue.pop(0)
            if self._patient_queue:
                return await self._async_show_patient_step()
            return self._async_finish_setup()

        return await self._async_show_patient_step()

    @callback
    def _async_finish_setup(self) -> FlowResult:
        data = {
            **self._server,
            CONF_PATIENTS: self._configured,
            # Only the custom delta is persisted; defaults come from const.
            CONF_CATALOG: {},
        }
        return self.async_create_entry(
            title=f"Medplum ({data[CONF_BASE_URL]})", data=data
        )
    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> MedplumOptionsFlowHandler:
        """Create the options flow. No constructor: it reads self.config_entry."""
        return MedplumOptionsFlowHandler()

def multi_select(options: dict[str, str]) -> selector.SelectSelector:
    """Checkbox multi-select (value=key, label=display)."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(value=k, label=v)
                for k, v in options.items()
            ],
            multiple=True,
            mode=selector.SelectSelectorMode.LIST,
        )
    )


class MedplumOptionsFlowHandler(config_entries.OptionsFlow):
    """Options: rediscover / edit patient / manage medications / settings."""

    _edit_state: dict[str, Any] | None = None

    @property
    def entry(self) -> config_entries.ConfigEntry:
        """Modern OptionsFlow: the entry arrives as self.config_entry."""
        return self.config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_show_menu(
            step_id="menu",
            menu_options=[
                "rediscover",
                "edit_patient",
                "manage_medications",
                "settings",
            ],
        )

    async def async_step_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Submission target for the options picker form."""
        return await self.async_step_init(user_input)

    # ------------------------------------------------------------- rediscover
    async def async_step_rediscover(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        session = async_get_clientsession(self.hass)
        client = MedplumClient(
            session,
            self.entry.data[CONF_BASE_URL],
            self.entry.data[CONF_CLIENT_ID],
            self.entry.data[CONF_CLIENT_SECRET],
        )
        errors: dict[str, str] = {}
        connected = {p["id"]: p for p in self.entry.data.get(CONF_PATIENTS) or []}

        if user_input is not None:
            keep_ids = list(user_input.get(CONF_PATIENTS) or [])
            patients = [
                connected[pid] if pid in connected else self._new_patient(pid)
                for pid in keep_ids
            ]
            data = dict(self.entry.data)
            data[CONF_PATIENTS] = patients
            self.hass.config_entries.async_update_entry(self.entry, data=data)
            return self.async_create_entry(title="", data=dict(self.entry.options))

        try:
            found = await client.async_get_patients()
        except MedplumError:
            return self.async_abort(reason="cannot_connect")

        options = {p["id"]: patient_label(p) for p in found}
        return self.async_show_form(
            step_id="rediscover",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_PATIENTS, default=sorted(connected.keys())
                    ): multi_select(options)
                }
            ),
            errors=errors,
        )

    def _new_patient(self, pid: str) -> dict[str, Any]:
        """Minimal record for a newly connected patient.

        Starts with zero medications — assign them via 'Edit a patient'.
        """
        return {
            "id": pid,
            ATTR_PATIENT_NAME: pid,
            ATTR_USER_ID: None,
            ATTR_MEDICATIONS: [],
        }

    # ------------------------------------------------------------ edit patient
    async def async_step_edit_patient(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        patients = self.entry.data.get(CONF_PATIENTS) or []
        if not patients:
            return self.async_abort(reason="no_connected_patients")
        picking = self._edit_state is None
        options = {str(i): p[ATTR_PATIENT_NAME] for i, p in enumerate(patients)}

        if picking:
            self._edit_state = {}
            return self.async_show_form(
                step_id="edit_patient",
                data_schema=vol.Schema(
                    {vol.Required("patient"): vol.In(options)}
                ),
            )

        if user_input is not None and "patient" in user_input:
            idx = int(user_input["patient"])
            self._edit_state = {"index": idx}
            return await self._async_show_edit_form(patients[idx])

        # submitted edit form
        idx = self._edit_state["index"]
        catalog = effective_catalog(self.entry.data)
        meds = assignable_medications(catalog)
        users = await _async_user_options(self.hass)
        patient = patients[idx]
        selected = list(user_input.get(ATTR_MEDICATIONS) or [])
        # Preserve existing assignment overrides for still-selected keys;
        # newly selected keys inherit catalog defaults.
        old = {a[ASSIGN_KEY]: a for a in patient[ATTR_MEDICATIONS]}
        assignments = [
            old[key] if key in old else a
            for key, a in zip(
                selected, build_assignments(selected, catalog), strict=False
            )
        ]
        patient[ATTR_PATIENT_NAME] = (
            user_input.get(ATTR_PATIENT_NAME) or patient[ATTR_PATIENT_NAME]
        )
        patient[ATTR_USER_ID] = user_input.get(ATTR_USER_ID) or None
        patient[ATTR_MEDICATIONS] = assignments
        data = dict(self.entry.data)
        data[CONF_PATIENTS] = patients
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        self._edit_state = None
        return self.async_create_entry(title="", data=dict(self.entry.options))

    async def _async_show_edit_form(self, patient: dict[str, Any]) -> FlowResult:
        catalog = effective_catalog(self.entry.data)
        meds = assignable_medications(catalog)
        users = await _async_user_options(self.hass)
        current = [a[ASSIGN_KEY] for a in patient[ATTR_MEDICATIONS]]
        return self.async_show_form(
            step_id="edit_patient",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        ATTR_PATIENT_NAME, default=patient[ATTR_PATIENT_NAME]
                    ): str,
                    vol.Optional(
                        ATTR_MEDICATIONS, default=current
                    ): multi_select(meds),
                    vol.Optional(
                        ATTR_USER_ID, default=patient.get(ATTR_USER_ID) or _USER_NONE
                    ): vol.In(users),
                }
            ),
        )

    # -------------------------------------------------------- manage medications
    async def async_step_manage_medications(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_show_menu(
            step_id="manage_medications",
            menu_options=["add_medication", "remove_medication"],
        )

    async def async_step_add_medication(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            key = str(user_input.get("key", "")).strip().lower().replace(" ", "_")
            if not key.replace("_", "").isalnum():
                errors["base"] = "bad_key"
            elif not str(user_input.get(CAT_RXNORM, "")).strip().isdigit():
                errors["base"] = "bad_rxnorm"
            elif key in effective_catalog(self.entry.data):
                errors["base"] = "key_exists"
            else:
                custom = dict(self.entry.data.get(CONF_CATALOG) or {})
                custom[key] = {
                    CAT_RXNORM: str(user_input[CAT_RXNORM]).strip(),
                    CAT_DISPLAY: user_input.get(CAT_DISPLAY, key),
                    CAT_DOSE_TEXT: user_input.get(
                        CAT_DOSE_TEXT, "1 dose"
                    ),
                    CAT_MAX_DOSES_24H: user_input.get(
                        CAT_MAX_DOSES_24H, 4
                    ),
                    CAT_SPACING_H: user_input.get(CAT_SPACING_H, 4.0),
                }
                data = dict(self.entry.data)
                data[CONF_CATALOG] = custom
                self.hass.config_entries.async_update_entry(self.entry, data=data)
                return self.async_create_entry(
                    title="", data=dict(self.entry.options)
                )

        return self.async_show_form(
            step_id="add_medication",
            data_schema=vol.Schema(
                {
                    vol.Required("key"): str,
                    vol.Required(CAT_RXNORM): str,
                    vol.Required(CAT_DISPLAY): str,
                    vol.Optional(CAT_DOSE_TEXT, default="1 dose"): str,
                    vol.Optional(CAT_MAX_DOSES_24H, default=4): int,
                    vol.Optional(CAT_SPACING_H, default=4.0): float,
                }
            ),
            errors=errors,
        )

    async def async_step_remove_medication(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        custom = dict(self.entry.data.get(CONF_CATALOG) or {})
        if user_input is not None:
            remove = set(user_input.get("keys") or [])
            remaining_custom = {k: v for k, v in custom.items() if k not in remove}
            patients = [dict(p) for p in self.entry.data.get(CONF_PATIENTS) or []]
            for patient in patients:
                patient[ATTR_MEDICATIONS] = [
                    a
                    for a in patient[ATTR_MEDICATIONS]
                    if a[ASSIGN_KEY] not in remove
                ]
            data = dict(self.entry.data)
            data[CONF_CATALOG] = remaining_custom
            data[CONF_PATIENTS] = patients
            self.hass.config_entries.async_update_entry(self.entry, data=data)
            return self.async_create_entry(title="", data=dict(self.entry.options))

        if not custom:
            return self.async_abort(reason="no_custom_medications")
        return self.async_show_form(
            step_id="remove_medication",
            data_schema=vol.Schema(
                {
                    vol.Optional("keys"): multi_select(
                        {k: v.get(CAT_DISPLAY, k) for k, v in custom.items()}
                    )
                }
            ),
        )

    # ---------------------------------------------------------------- settings
    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        current = dict(self.entry.options)
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_FEVER_THRESHOLD,
                        default=current.get(
                            CONF_FEVER_THRESHOLD, DEFAULT_FEVER_THRESHOLD_C
                        ),
                    ): float,
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=current.get(
                            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                        ),
                    ): int,
                    vol.Required(
                        CONF_EPISODE_GAP_H,
                        default=current.get(
                            CONF_EPISODE_GAP_H, DEFAULT_EPISODE_GAP_H
                        ),
                    ): float,
                    vol.Optional(
                        CONF_TEMP_UNIT,
                        default=entry.data.get(CONF_TEMP_UNIT, TEMP_UNIT_SYSTEM),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=TEMP_UNIT_SYSTEM, label="System default"),
                                selector.SelectOptionDict(value="°C", label="Celsius (°C)"),
                                selector.SelectOptionDict(value="°F", label="Fahrenheit (°F)"),
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )
