"""Config and options flows for the Medplum integration."""
from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigFlow,
    OptionsFlow,
)

from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from homeassistant.config_entries import ConfigFlow, OptionsFlow

try:
    from homeassistant.config_entries import OptionsFlowWithReload
except ImportError:
    # HA < 2026.6: fall back to plain OptionsFlow (update listener era)
    OptionsFlowWithReload = OptionsFlow

from .api import MedplumAuthError, MedplumClient, MedplumError
from .const import (
    ATTR_CATALOG,
    ATTR_MEDICATIONS,
    ATTR_USER_ID,
    CAT_DISPLAY,
    CAT_DOSE_TEXT,
    CAT_FORMULATION,
    CAT_KEY,
    CAT_MAX_DOSES_24H,
    CAT_MIN_SPACING_H,
    CAT_RXNORM,
    CONF_BASE_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_EPISODE_GAP_H,
    CONF_FEVER_THRESHOLD,
    CONF_PATIENTS,
    CONF_TEMP_UNIT,
    DEFAULT_CATALOG,
    DEFAULT_EPISODE_GAP_H,
    DEFAULT_FEVER_THRESHOLD,
    DOMAIN,
    TEMP_UNIT_SYSTEM,
    FORMULATION_OPTIONS,
)
from .rxnav import RxNavError, async_lookup_ndc, async_search_by_name

_LOGGER = logging.getLogger(__name__)

STEP_SERVER = "server"
STEP_PATIENTS = "patients"
STEP_PATIENT = "patient"

MENU_ACTIONS = ("create_patient", "rediscover", "edit_patient", "manage_medications", "settings")

# Lookup mode selectors (Phase 2.2: NDC/name lookup)
LOOKUP_MODE_NDC = "ndc"
LOOKUP_MODE_NAME = "name"
LOOKUP_MODE_MANUAL = "manual"

# NDC shape: three digit groups separated by dashes. Segment widths vary
# by FDA configuration (4-4-2, 5-3-2, 5-4-2, ...), so validate the shape,
# not fixed widths.
NDC_PATTERN = r"\d+-\d+-\d+"


def prettify_drug_name(name: str) -> str:
    """Cosmetic casing for a RxNorm concept name used as a display default.

    RxNorm's concept names lowercase the ingredient words
    ("ferrous sulfate 220 MG/ML Oral Suspension"). For a family-facing
    catalog that reads inconsistently: capitalize purely-lowercase
    alphabetic tokens (ingredient words), preserve tokens that are
    already uppercase (MG, ML), and leave mixed/non-alphabetic tokens
    (doses, 25-200, [Advil], aspirin/dipyridamole) verbatim so strengths
    and qualifiers remain exactly as RxNav rendered them.
    """
    return " ".join(
        w if w.isupper() else w.capitalize()
        for w in name.strip().split()
    )


# ----------------------------------------------------------------------
# Shared helpers
# ----------------------------------------------------------------------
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


def single_select(options: dict[str, str]) -> selector.SelectSelector:
    """Dropdown single-select (value=key, label=display)."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(value=k, label=v)
                for k, v in options.items()
            ],
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def patient_label(patient: dict[str, Any]) -> str:
    """Human label WITHOUT birthDate (DoB belongs in context, not identity)."""
    names = patient.get("name") or []
    if not names:
        return str(patient.get("id", "Unnamed"))
    n = names[0]
    given = " ".join(n.get("given") or [])
    label = f"{given} {n.get('family') or ''}".strip()
    return label or n.get("text") or str(patient.get("id", "Unnamed"))


def effective_catalog(entry) -> dict[str, dict[str, Any]]:
    """The entry's medication catalog, the single source of truth.

    Since 1.2.0 the catalog lives entirely in entry data (seeded from
    DEFAULT_CATALOG at entry creation, migrated for pre-1.2.0 entries);
    const.py's list is a seed for fresh installs only. Coordinator and
    services consume this unchanged.
    """
    catalog: dict[str, dict[str, Any]] = {}
    for c in entry.data.get(ATTR_CATALOG) or []:
        catalog[c[CAT_KEY]] = dict(c)
    return catalog


def coded_catalog(catalog: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Multiselect options for meds that HAVE a verified RxNorm code.

    Uncoded entries are excluded: never assign a medication whose code is
    a guess or blank.
    """
    return {
        k: v[CAT_DISPLAY]
        for k, v in catalog.items()
        if v.get(CAT_RXNORM)
    }


def formulation_selector() -> selector.SelectSelector:
    """Dropdown for the catalog formulation field (icon choice).

    Labels come from const.FORMULATION_OPTIONS — one source of truth for
    what the forms offer and what icons.py maps.
    """
    return single_select(dict(FORMULATION_OPTIONS))


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "med"


# ----------------------------------------------------------------------
# Config flow
# ----------------------------------------------------------------------
class MedplumConfigFlow(ConfigFlow, domain=DOMAIN):
    """Medplum setup: server -> discover patients -> per-patient assignment."""

    VERSION = 1
    MINOR_VERSION = 3  # 1.2.0: catalog unified into entry data (seeded); older
    # entries migrate in async_migrate_entry.

    def __init__(self) -> None:
        self._base_url: str = ""
        self._client_id: str = ""
        self._client_secret: str = ""
        self._labels: dict[str, str] = {}
        self._dobs: dict[str, str] = {}
        self._selected_ids: list[str] = []
        self._patient_configs: list[dict[str, Any]] = []
        self._index: int = 0

    # Entry point -----------------------------------------------------
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """HA's first call; delegate to the server step."""
        return await self.async_step_server(user_input)

    async def async_step_server(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1: base URL + client credentials, validated live."""
        errors: dict[str, str] = {}
        if user_input is not None:
            base = user_input[CONF_BASE_URL].strip().rstrip("/")
            client = MedplumClient(
                base,
                user_input[CONF_CLIENT_ID].strip(),
                user_input[CONF_CLIENT_SECRET],
                async_get_clientsession(self.hass),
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
                self._base_url = base
                self._client_id = user_input[CONF_CLIENT_ID].strip()
                self._client_secret = user_input[CONF_CLIENT_SECRET]
                patients.sort(key=patient_label)
                self._labels = {p["id"]: patient_label(p) for p in patients}
                self._dobs = {
                    p["id"]: (p.get("birthDate") or "") for p in patients
                }
                return await self.async_step_patients(None)

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_BASE_URL,
                    default=(user_input or {}).get(CONF_BASE_URL, ""),
                ): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.URL
                    )
                ),
                vol.Required(CONF_CLIENT_ID): str,
                vol.Required(CONF_CLIENT_SECRET): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id=STEP_SERVER, data_schema=schema, errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Reconfigure URL/credentials without losing patient config."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            base = user_input[CONF_BASE_URL].strip().rstrip("/")
            client = MedplumClient(
                base,
                user_input[CONF_CLIENT_ID].strip(),
                user_input[CONF_CLIENT_SECRET],
                async_get_clientsession(self.hass),
            )
            try:
                await client.async_get_access_token()
                await client.async_get_patients()
            except MedplumAuthError as err:
                _LOGGER.warning("Medplum reconfigure auth failed: %s", err)
                errors["base"] = "invalid_auth"
            except MedplumError as err:
                _LOGGER.warning("Medplum reconfigure connection failed: %s", err)
                errors["base"] = "cannot_connect"
            else:
                data = dict(entry.data)
                data[CONF_BASE_URL] = base
                data[CONF_CLIENT_ID] = user_input[CONF_CLIENT_ID].strip()
                data[CONF_CLIENT_SECRET] = user_input[CONF_CLIENT_SECRET]
                self.hass.config_entries.async_update_entry(entry, data=data)
                return self.async_update_reload_and_abort(
                    entry, reason="reconfigure_successful"
                )

        current = entry.data
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BASE_URL, default=current.get(CONF_BASE_URL, "")
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.URL
                        )
                    ),
                    vol.Required(
                        CONF_CLIENT_ID, default=current.get(CONF_CLIENT_ID, "")
                    ): str,
                    vol.Required(
                        CONF_CLIENT_SECRET,
                        default=current.get(CONF_CLIENT_SECRET, ""),
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    ),
                }
            ),
            errors=errors,
        )
    
    # Step 2: discovery multi-select ------------------------------------
    async def async_step_patients(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Opt-in patient connection; zero selections is allowed."""
        if user_input is not None:
            self._selected_ids = sorted(user_input.get(CONF_PATIENTS, []))
            if not self._selected_ids:
                return self._async_finish_setup()
            self._index = 0
            self._patient_configs = []
            return self._async_show_patient_step()

        return self.async_show_form(
            step_id=STEP_PATIENTS,
            data_schema=vol.Schema(
                {vol.Optional(CONF_PATIENTS, default=[]): multi_select(self._labels)}
            ),
            errors={},
            description_placeholders={"count": str(len(self._labels))},
        )

    # Step 3+: per-patient assignment -----------------------------------
    def _async_show_patient_step(self) -> FlowResult:
        pid = self._selected_ids[self._index]
        catalog = coded_catalog(effective_catalog_from_plain(DEFAULT_CATALOG))
        return self.async_show_form(
            step_id=STEP_PATIENT,
            data_schema=vol.Schema(
                {
                    vol.Optional(ATTR_MEDICATIONS, default=[]): multi_select(catalog),
                }
            ),
            description_placeholders={
                "patient_name": self._labels.get(pid, pid),
                "patient_dob": self._dobs.get(pid) or "unknown",
                "index": str(self._index + 1),
                "total": str(len(self._selected_ids)),
            },
        )

    async def async_step_patient(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Save this patient's assignment, advance to the next or finish."""
        pid = self._selected_ids[self._index]
        self._patient_configs.append(
            {
                "id": pid,
                "name": self._labels.get(pid, pid),
                "medications": [
                    {"key": key} for key in sorted(user_input.get(ATTR_MEDICATIONS, []))
                ],
                ATTR_USER_ID: None,
            }
        )
        self._index += 1
        if self._index < len(self._selected_ids):
            return self._async_show_patient_step()
        return self._async_finish_setup()

    def _async_finish_setup(self) -> FlowResult:
        host = self._base_url.split("//", 1)[-1]
        return self.async_create_entry(
            title=f"Medplum ({host})",
            data={
                CONF_BASE_URL: self._base_url,
                CONF_CLIENT_ID: self._client_id,
                CONF_CLIENT_SECRET: self._client_secret,
                CONF_PATIENTS: self._patient_configs,
                ATTR_CATALOG: [dict(c) for c in DEFAULT_CATALOG],
                CONF_FEVER_THRESHOLD: DEFAULT_FEVER_THRESHOLD,
                CONF_EPISODE_GAP_H: DEFAULT_EPISODE_GAP_H,
                CONF_TEMP_UNIT: TEMP_UNIT_SYSTEM,
            },
        )

    @staticmethod
    def async_get_options_flow(
        config_entry,
    ) -> MedplumOptionsFlowHandler:
        """Create the options flow. No constructor: it reads self.config_entry."""
        return MedplumOptionsFlowHandler()


def effective_catalog_from_plain(catalog_list: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """A plain catalog list -> keyed dict (used before an entry exists)."""
    return {c[CAT_KEY]: dict(c) for c in catalog_list}


# ----------------------------------------------------------------------
# Options flow
# ----------------------------------------------------------------------
class MedplumOptionsFlowHandler(OptionsFlowWithReload):
    """Menu-driven options: rediscover, edit patient, catalog, settings."""

    _edit_state: dict[str, Any] | None = None

    def __init__(self) -> None:
        self._labels: dict[str, str] = {}
        self._dobs: dict[str, str] = {}
        self._redis_queue: list[str] = []
        self._redis_retained: list[dict[str, Any]] = []
        self._redis_new: list[dict[str, Any]] = []
        self._dose_queue: list[dict[str, Any]] = []
        self._dose_index: int = 0
        self._dose_pending_user_id: str | None = None
        self._lookup_candidates: list[dict[str, str]] = []
        self._lookup_source: str = ""
        self._med_prefill: dict[str, str] = {}
        self._edit_med_key: str | None = None
        self._dirty: bool = False  # entry data mutated: reload on Done
        self._np: dict[str, str] = {}
        self._dup_matches: list[dict[str, Any]] = []

    @property
    def entry(self):
        """Modern OptionsFlow: the entry arrives as self.config_entry."""
        return self.config_entry

    def _pid_name(self, pid: str) -> str:
        for p in self.entry.data.get(CONF_PATIENTS, []):
            if p["id"] == pid:
                return str(p.get("name", pid))
        return pid
    
    def _client_from_entry(self) -> MedplumClient:
        d = self.entry.data
        return MedplumClient(
            d[CONF_BASE_URL],
            d[CONF_CLIENT_ID],
            d[CONF_CLIENT_SECRET],
            async_get_clientsession(self.hass),
        )

    def _update_data(self, updates: dict[str, Any]) -> None:
        """Merge into entry data (async_update_entry).

        Marks the flow dirty: Done schedules an entry reload so buttons,
        sensors, and the coordinator pick up the new state without a
        manual reload. Covers every mutation — catalog add/edit/remove,
        patient assignments, doses, rediscover, settings — because they
        all persist through here.
        """
        data = dict(self.entry.data)
        data.update(updates)
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        self._dirty = True

    async def _async_fetch_patients(self) -> list[dict[str, Any]]:
        client = self._client_from_entry()
        patients = await client.async_get_patients()
        patients.sort(key=patient_label)
        self._labels = {p["id"]: patient_label(p) for p in patients}
        self._dobs = {p["id"]: (p.get("birthDate") or "") for p in patients}
        return patients

    async def _async_user_options(self) -> dict[str, str]:
        """value=HA user id, label=friendly name. '' = no linked user."""
        method = getattr(self.hass.auth, "async_get_users", None) or (
            self.hass.auth.async_list_users
        )
        try:
            users = await method()
        except Exception:  # noqa: BLE001 — degrade to no-user options
            users = []
        opts = {"": "No linked user"}
        for u in users:
            if getattr(u, "id", None):
                opts[u.id] = u.name or str(u.id)[:8]
        return opts

    # Menu ---------------------------------------------------------------
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Options picker. Submission arrives via async_step_menu."""
        if user_input is not None:
            action = user_input.get("next_action", "done")
            if action == "done":
                if self._dirty:
                    # Entry data changed while this options flow was
                    # open — schedule a reload so the coordinator,
                    # buttons, and sensors pick up the new state.
                    # _dirty is set by _update_data, which every
                    # mutation (catalog, assignments, doses, settings)
                    # funnels through.
                    er = self.config_entry
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(er.entry_id)
                    )
                return self.async_create_entry(title="", data={})
            return await getattr(self, f"async_step_{action}")()

        actions = {
            "create_patient": "Add a patient (create in Medplum)",
            "rediscover": "Discover patients",
            "edit_patient": "Edit a patient's medications",
            "manage_medications": "Manage medication catalog",
            "settings": "Settings (fever threshold, episode gap, units)",
            "done": "Done",
        }
        return self.async_show_form(
            step_id="menu",
            data_schema=vol.Schema(
                {vol.Required("next_action"): single_select(actions)}
            ),
        )

    async def async_step_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Submission target for the options picker form."""
        return await self.async_step_init(user_input)

    # Rediscover -----------------------------------------------------------
    async def async_step_rediscover(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Re-discover patients: pre-checked = currently connected."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = set(user_input.get(CONF_PATIENTS, []))
            current = {p["id"]: p for p in self.entry.data.get(CONF_PATIENTS, [])}
            self._redis_retained = [p for pid, p in current.items() if pid in selected]
            new_ids = sorted(selected - set(current))
            if new_ids:
                self._redis_queue = new_ids
                self._redis_new = []
                return await self.async_step_assign_new(None)
            self._update_data({CONF_PATIENTS: self._redis_retained})
            return await self.async_step_init(None)

        try:
            await self._async_fetch_patients()
        except (MedplumAuthError, MedplumError) as err:
            _LOGGER.warning("Medplum rediscover failed: %s", err)
            errors["base"] = "cannot_connect"
            return self.async_show_form(
                step_id="rediscover", data_schema=vol.Schema({}), errors=errors
            )
        connected = [p["id"] for p in self.entry.data.get(CONF_PATIENTS, [])]
        return self.async_show_form(
            step_id="rediscover",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_PATIENTS, default=sorted(connected)
                    ): multi_select(self._labels)
                }
            ),
            errors=errors,
            description_placeholders={
                "count": str(len(self._labels)),
                "connected": str(len(connected)),
            },
        )

    async def async_step_assign_new(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Assign medications to each newly connected patient, in sequence."""
        catalog = coded_catalog(effective_catalog(self.entry))
        if user_input is not None:
            pid = self._redis_queue.pop(0)
            self._redis_new.append(
                {
                    "id": pid,
                    "name": self._labels.get(pid, pid),
                    "medications": [
                        {"key": k} for k in sorted(user_input.get(ATTR_MEDICATIONS, []))
                    ],
                    ATTR_USER_ID: None,
                }
            )
            if not self._redis_queue:
                self._update_data(
                    {CONF_PATIENTS: self._redis_retained + self._redis_new}
                )
                return await self.async_step_init(None)
            user_input = None  # fall through to next patient's form

        pid = self._redis_queue[0]
        return self.async_show_form(
            step_id="assign_new",
            data_schema=vol.Schema(
                {vol.Optional(ATTR_MEDICATIONS, default=[]): multi_select(catalog)}
            ),
            description_placeholders={
                "patient_name": self._labels.get(pid, pid),
                "patient_dob": self._dobs.get(pid) or "unknown",
                "remaining": str(len(self._redis_queue)),
            },
        )

    # Patient creation (Phase 2.3) ----------------------------------------
    def _create_patient_schema(self) -> vol.Schema:
        np = self._np
        return vol.Schema(
            {
                vol.Required("given", default=np.get("given", "")): str,
                vol.Required("family", default=np.get("family", "")): str,
                vol.Required("birth_date", default=np.get("birth_date", "")): selector.DateSelector(
                    selector.DateSelectorConfig()
                ),
                vol.Optional("gender", default=np.get("gender", "")): single_select(
                    {
                        "": "Unspecified",
                        "female": "Female",
                        "male": "Male",
                        "other": "Other",
                    }
                ),
            }
        )

    async def async_step_create_patient(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1: capture the identity. Friction is deliberate — patient
        creation is an identity operation like medication codes."""
        if user_input is not None:
            bd = user_input.get("birth_date")
            self._np = {
                "given": str(user_input["given"]).strip(),
                "family": str(user_input["family"]).strip(),
                "birth_date": str(getattr(bd, "isoformat", lambda: bd)()),
                "gender": str(user_input.get("gender") or "").strip(),
            }
            return await self.async_step_create_patient_check(None)
        return self.async_show_form(
            step_id="create_patient",
            data_schema=self._create_patient_schema(),
        )

    async def async_step_create_patient_check(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2: MANDATORY duplicate check before any POST.

        `Patient?name={family}&birthdate={dob}`; a build that does not
        index `birthdate` on Patient degrades to a name search with the
        birth date re-checked client-side (standing rule: assume a search
        parameter is not indexed until probed).
        """
        if user_input is not None:
            if user_input.get("confirm_create") == "create":
                # Override: cooling-off stays. Lands disconnected on
                # purpose; connect deliberately via Discover.
                return await self._async_create_patient(auto_connect=False)
            self._np = {}
            self._dup_matches = []
            return await self.async_step_init(None)

        np = self._np
        client = self._client_from_entry()
        params: dict[str, str] = {"name": np["family"], "_count": "50"}
        try:
            try:
                entries = await client.async_search(
                    "Patient", {**params, "birthdate": np["birth_date"]}
                )
            except MedplumError:
                # Unindexed-parameter 400s land here (the `date` lesson);
                # fall back to name search and re-filter client-side.
                entries = await client.async_search("Patient", params)
            self._dup_matches = [
                e["resource"]
                for e in entries
                if (e.get("resource") or {}).get("birthDate") == np["birth_date"]
            ]
        except (MedplumAuthError, MedplumError) as err:
            _LOGGER.warning("Medplum duplicate check failed: %s", err)
            return self.async_show_form(
                step_id="create_patient",
                data_schema=self._create_patient_schema(),
                errors={"base": "cannot_connect"},
            )

        if not self._dup_matches:
            # Clean check — nothing matches; the duplicate gate already did
            # its job, so create AND connect in one motion (pre-community:
            # the extra Discover round-trip was ceremony, not safety).
            return await self._async_create_patient(auto_connect=True)

        return self.async_show_form(
            step_id="create_patient_check",
            data_schema=vol.Schema(
                {
                    vol.Required("confirm_create"): single_select(
                        {
                            "cancel": "Cancel — do not create",
                            "create": "Create anyway",
                        }
                    )
                }
            ),
            description_placeholders={
                "count": str(len(self._dup_matches)),
                "matches": "; ".join(
                    patient_label(m) for m in self._dup_matches
                ),
            },
        )

    async def _async_create_patient(self, auto_connect: bool) -> FlowResult:
        """POST the Patient, then optionally connect it in the same motion.

        auto_connect=True: clean duplicate check -> one-motion create +
        connect (medication assignment still runs through Edit a patient;
        that part of the chain keeps its friction).
        auto_connect=False: duplicate-override -> cooling-off in the
        disconnected pool on purpose; connect via Discover when sure.
        """
        client = self._client_from_entry()
        np = self._np
        payload: dict[str, Any] = {
            "resourceType": "Patient",
            "name": [{"family": np["family"], "given": [np["given"]]}],
            "birthDate": np["birth_date"],
        }
        if np["gender"]:
            payload["gender"] = np["gender"]
        try:
            created = await client.async_create("Patient", payload)
        except MedplumError as err:
            _LOGGER.warning("Medplum patient creation failed: %s", err)
            return self.async_show_form(
                step_id="create_patient",
                data_schema=self._create_patient_schema(),
                errors={"base": "create_failed"},
            )
        created_id = str(created.get("id", ""))
        label = f"{np['given']} {np['family']}".strip()
        self._np = {}
        self._dup_matches = []

        connected = False
        if auto_connect:
            # Same mutation Discover performs for a new patient: append to
            # CONF_PATIENTS (medications empty; assignment is Edit a
            # patient's job). Defensive guard: skip if somehow already
            # connected (retry-after-partial-failure).
            current = self.entry.data.get(CONF_PATIENTS, [])
            if not any(p.get("id") == created_id for p in current):
                self._update_data(
                    {
                        CONF_PATIENTS: current
                        + [
                            {
                                "id": created_id,
                                "name": label,
                                ATTR_MEDICATIONS: [],
                                ATTR_USER_ID: None,
                            }
                        ]
                    }
                )
                connected = True
                # The flow aborts below, so Done (which normally turns the
                # dirty flag into an entry reload) never happens — schedule
                # the reload ourselves so the new patient's entities appear
                # without a manual restart. Task runs after this flow
                # finishes its abort.
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(self.entry.entry_id)
                )
                _LOGGER.info(
                    "Created Medplum patient %s (%s) — connected",
                    label,
                    created_id,
                )
            else:
                _LOGGER.info(
                    "Created Medplum patient %s (%s) — already connected, "
                    "skipping auto-connect", label, created_id
                )
        else:
            _LOGGER.info(
                "Created Medplum patient %s (%s) — deposited to the "
                "disconnected pool (duplicate override), not connected",
                label,
                created_id,
            )

        return self.async_abort(
            reason="patient_created_connected" if connected else "patient_created",
            description_placeholders={"patient": label, "id": created_id},
        )

    # Edit patient ---------------------------------------------------------
    async def async_step_edit_patient(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Phase 1: pick which connected patient to edit."""
        if user_input is not None:
            self._edit_state = {"pid": user_input["pid"]}
            return await self.async_step_edit_detail(None)

        patients = {p["id"]: p for p in self.entry.data.get(CONF_PATIENTS, [])}
        options = {pid: p.get("name", pid) for pid, p in patients.items()}
        return self.async_show_form(
            step_id="edit_patient",
            data_schema=vol.Schema(
                {vol.Required("pid"): single_select(options)}
            ),
        )

    async def async_step_edit_detail(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Phase 2: edit one patient's medications and user link."""
        patients = {p["id"]: p for p in self.entry.data.get(CONF_PATIENTS, [])}
        pid = self._edit_state["pid"]
        conf = patients[pid]
        catalog = coded_catalog(effective_catalog(self.entry))

        if user_input is not None:
            meds = sorted(user_input.get(ATTR_MEDICATIONS, []))
            existing = {m["key"]: dict(m) for m in conf.get(ATTR_MEDICATIONS, [])}
            # Preserve stored doses for still-selected meds; strip for removed
            self._dose_queue = [existing.get(k, {"key": k}) for k in meds]
            self._dose_pending_user_id = user_input.get(ATTR_USER_ID) or None
            if not self._dose_queue:
                return await self._save_assignments(pid, [], self._dose_pending_user_id)
            self._dose_index = 0
            return self._show_dose_step(pid)

        current = [m["key"] for m in conf.get(ATTR_MEDICATIONS, [])]
        users = await self._async_user_options()
        return self.async_show_form(
            step_id="edit_detail",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        ATTR_MEDICATIONS, default=current
                    ): multi_select(catalog),
                    vol.Optional(
                        ATTR_USER_ID, default=conf.get(ATTR_USER_ID) or ""
                    ): single_select(users),
                }
            ),
            description_placeholders={"patient_name": conf.get("name", pid)},
        )

    def _show_dose_step(self, pid: str) -> FlowResult:
        """Show the dose form for the current medication in the queue."""
        med = self._dose_queue[self._dose_index]
        catalog = effective_catalog(self.entry)
        display = catalog.get(med["key"], {}).get(CAT_DISPLAY, med["key"])
        return self.async_show_form(
            step_id="dose",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "dose_value", default=med.get("dose_value")
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0.1, max=60, step=0.01,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        "dose_unit", default=med.get("dose_unit") or "ml"
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value="ml", label="mL (milliliters)"),
                                selector.SelectOptionDict(value="mg", label="mg (milligrams)"),
                                selector.SelectOptionDict(value="tab", label="Tablet(s)"),
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            description_placeholders={
                "patient_name": self._pid_name(pid),
                "med_name": display,
                "index": str(self._dose_index + 1),
                "total": str(len(self._dose_queue)),
            },
        )

    async def async_step_dose(self, user_input=None):
        pid = self._edit_state["pid"] if self._edit_state else None
        if pid is None:
            return self.async_abort(reason="edit_state_lost")
        if user_input is not None:
            med = self._dose_queue[self._dose_index]
            med["dose_value"] = float(user_input["dose_value"])
            med["dose_unit"] = user_input.get("dose_unit", "ml")
            self._dose_index += 1
            if self._dose_index >= len(self._dose_queue):
                return await self._save_assignments(pid, self._dose_queue, self._dose_pending_user_id)
        return self._show_dose_step(pid)

    async def _save_assignments(
        self, pid: str, meds: list[dict[str, Any]], user_id: str | None
    ) -> FlowResult:
        """Persist the walked assignments and return to the menu."""
        new_list = []
        for p in self.entry.data.get(CONF_PATIENTS, []):
            if p["id"] == pid:
                q = dict(p)
                q["medications"] = meds
                q[ATTR_USER_ID] = user_id
                new_list.append(q)
            else:
                new_list.append(p)
        self._edit_state = None
        self._update_data({CONF_PATIENTS: new_list})
        return await self.async_step_init(None)

    # Manage medications ------------------------------------------------------
    async def async_step_manage_medications(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Hub for catalog maintenance."""
        if user_input is not None and "catalog_action" in user_input:
            action = user_input["catalog_action"]
            if action == "done":
                return await self.async_step_init(None)
            return await getattr(self, f"async_step_{action}")()

        actions = {
            "add_medication": "Add a custom medication",
            "edit_medication": "Edit a medication",
            "remove_medication": "Remove a medication",
            "done": "Back",
        }
        return self.async_show_form(
            step_id="manage_medications",
            data_schema=vol.Schema(
                {vol.Required("catalog_action"): single_select(actions)}
            ),
        )

    # Lookup (Phase 2.2) ----------------------------------------------------
    async def async_step_add_medication(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Entry point for adding: NDC/name lookup first, manual as escape."""
        # Route through the lookup step; manual entry is reachable from
        # there. Kept as a distinct step so the manage_medications menu
        # action name ("add_medication") keeps working unchanged.
        return await self.async_step_lookup(None)

    async def async_step_lookup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Look up a medication by NDC (off the bottle) or by name."""
        errors: dict[str, str] = {}
        if user_input is not None:
            mode = user_input.get("lookup_mode", LOOKUP_MODE_MANUAL)
            session = async_get_clientsession(self.hass)

            if mode == LOOKUP_MODE_NDC:
                ndc = str(user_input.get("ndc", "")).strip()
                if not ndc:
                    errors["base"] = "lookup_no_input"
                elif not re.fullmatch(NDC_PATTERN, ndc):
                    errors["base"] = "lookup_bad_ndc"
                else:
                    try:
                        candidates = await async_lookup_ndc(session, ndc)
                    except RxNavError as err:
                        _LOGGER.warning("RxNav NDC lookup failed: %s", err)
                        errors["base"] = "lookup_unavailable"
                    else:
                        if candidates:
                            self._lookup_candidates = candidates
                            self._lookup_source = LOOKUP_MODE_NDC
                            return await self.async_step_lookup_confirm(None)
                        errors["base"] = "lookup_no_match"

            elif mode == LOOKUP_MODE_NAME:
                name = str(user_input.get("drug_name", "")).strip()
                if not name:
                    errors["base"] = "lookup_no_input"
                else:
                    try:
                        candidates = await async_search_by_name(session, name)
                    except RxNavError as err:
                        _LOGGER.warning("RxNav name search failed: %s", err)
                        errors["base"] = "lookup_unavailable"
                    else:
                        if candidates:
                            self._lookup_candidates = candidates
                            self._lookup_source = LOOKUP_MODE_NAME
                            return await self.async_step_lookup_confirm(None)
                        errors["base"] = "lookup_no_match"

            # LOOKUP_MODE_MANUAL or error fallthrough: keep showing the
            # lookup form; manual entry is a separate menu-style option
            # handled below in the form schema.
            if mode == LOOKUP_MODE_MANUAL and not errors:
                return await self.async_step_manual_medication(None)

        schema = vol.Schema(
            {
                vol.Required("lookup_mode"): single_select(
                    {
                        LOOKUP_MODE_NDC: "By NDC (from the bottle)",
                        LOOKUP_MODE_NAME: "By drug name",
                        LOOKUP_MODE_MANUAL: "Enter RxCUI manually",
                    }
                ),
                vol.Optional("ndc", default=""): str,
                vol.Optional("drug_name", default=""): str,
            }
        )
        return self.async_show_form(
            step_id="lookup", data_schema=schema, errors=errors
        )

    async def async_step_lookup_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick the right concept from the RxNav candidates."""
        errors: dict[str, str] = {}
        if user_input is not None:
            choice = user_input.get("rxcui_choice")
            chosen = next(
                (c for c in self._lookup_candidates if c["rxcui"] == choice), None
            )
            if chosen is None:
                errors["base"] = "lookup_invalid_choice"
            else:
                # Store prefill in flow state; the manual form renders it
                # as field DEFAULTS only (never as a validated submission).
                self._med_prefill = {
                    CAT_RXNORM: chosen["rxcui"],
                    CAT_DISPLAY: prettify_drug_name(chosen["name"]),
                }
                return await self.async_step_manual_medication(None)

        options = {}
        for c in self._lookup_candidates:
            label = c["name"]
            if c["tty"]:
                label = f"{label} ({c['tty']})"
            # Prefix with RxCUI so duplicate names remain distinguishable
            options[c["rxcui"]] = f"[{c['rxcui']}] {label}"
        return self.async_show_form(
            step_id="lookup_confirm",
            data_schema=vol.Schema(
                {vol.Required("rxcui_choice"): single_select(options)}
            ),
            errors=errors,
            description_placeholders={
                "count": str(len(self._lookup_candidates)),
            },
        )

    async def async_step_manual_medication(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add a catalog entry, optionally prefilled by a lookup.

        user_input=None means "show the form" (rendering any stored
        prefill from the lookup path as field defaults). A real form
        submission arrives here as user_input and is validated and saved.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            rxnorm = str(user_input.get(CAT_RXNORM, "")).strip()
            display = str(user_input.get(CAT_DISPLAY, "")).strip()
            if not rxnorm.isdigit():
                errors[CAT_RXNORM] = "empty_rxnorm"
            elif not display:
                errors[CAT_DISPLAY] = "missing_display"
            else:
                key = slugify(display)
                if key in {c[CAT_KEY] for c in DEFAULT_CATALOG}:
                    key = f"{key}_custom"
                entry_dict = {
                    CAT_KEY: key,
                    CAT_RXNORM: rxnorm,
                    CAT_DISPLAY: display,
                    CAT_FORMULATION: str(user_input.get(CAT_FORMULATION) or ""),
                    CAT_DOSE_TEXT: str(user_input.get(CAT_DOSE_TEXT, "")).strip()
                    or "1 dose",
                    CAT_MAX_DOSES_24H: int(user_input.get(CAT_MAX_DOSES_24H) or 5),
                    CAT_MIN_SPACING_H: int(user_input.get(CAT_MIN_SPACING_H) or 4),
                }
                catalog = [
                    c for c in self.entry.data.get(ATTR_CATALOG) or []
                    if c[CAT_KEY] != key
                ]
                catalog.append(entry_dict)
                self._update_data({ATTR_CATALOG: catalog})
                self._med_prefill = {}
                return await self.async_step_manage_medications(None)

        schema = vol.Schema(
            {
                vol.Required(
                    CAT_DISPLAY, default=self._med_prefill.get(CAT_DISPLAY, "")
                ): str,
                vol.Required(
                    CAT_RXNORM, default=self._med_prefill.get(CAT_RXNORM, "")
                ): str,
                vol.Optional(
                    CAT_FORMULATION, default=""
                ): formulation_selector(),
                vol.Optional(CAT_DOSE_TEXT, default="1 dose"): str,
                vol.Optional(
                    CAT_MAX_DOSES_24H, default=5
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=24, step=1)
                ),
                vol.Optional(
                    CAT_MIN_SPACING_H, default=4
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=24, step=1)
                ),
            }
        )
        return self.async_show_form(
            step_id="manual_medication", data_schema=schema, errors=errors
        )

    # Edit medication (Phase 2.2 review round) -------------------------
    async def async_step_edit_medication(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Phase 1: pick which catalog entry to edit (any entry)."""
        catalog = self.entry.data.get(ATTR_CATALOG) or []
        if not catalog:
            return self.async_abort(reason="no_medications")
        if user_input is not None:
            self._edit_med_key = user_input["edit_key"]
            return await self.async_step_edit_medication_detail(None)

        options = {c[CAT_KEY]: c[CAT_DISPLAY] for c in catalog}
        return self.async_show_form(
            step_id="edit_medication",
            data_schema=vol.Schema(
                {vol.Required("edit_key"): single_select(options)}
            ),
        )

    async def async_step_edit_medication_detail(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Phase 2: edit one catalog entry. The key stays immutable so
        patient assignments never orphan; everything else is editable."""
        catalog = self.entry.data.get(ATTR_CATALOG) or []
        current = next((c for c in catalog if c[CAT_KEY] == self._edit_med_key), None)
        if current is None:
            return self.async_abort(reason="no_medications")

        errors: dict[str, str] = {}
        if user_input is not None:
            rxnorm = str(user_input.get(CAT_RXNORM, "")).strip()
            display = str(user_input.get(CAT_DISPLAY, "")).strip()
            if not rxnorm.isdigit():
                errors[CAT_RXNORM] = "empty_rxnorm"
            elif not display:
                errors[CAT_DISPLAY] = "missing_display"
            else:
                new_entry = dict(current)
                new_entry[CAT_RXNORM] = rxnorm
                new_entry[CAT_DISPLAY] = display
                new_entry[CAT_FORMULATION] = str(
                    user_input.get(CAT_FORMULATION)
                    or current.get(CAT_FORMULATION)
                    or ""
                )
                new_entry[CAT_DOSE_TEXT] = (
                    str(user_input.get(CAT_DOSE_TEXT, "")).strip()
                    or current.get(CAT_DOSE_TEXT)
                    or "1 dose"
                )
                new_entry[CAT_MAX_DOSES_24H] = int(
                    user_input.get(CAT_MAX_DOSES_24H)
                    or current.get(CAT_MAX_DOSES_24H)
                    or 5
                )
                new_entry[CAT_MIN_SPACING_H] = int(
                    user_input.get(CAT_MIN_SPACING_H)
                    or current.get(CAT_MIN_SPACING_H)
                    or 4
                )
                catalog = [
                    c for c in catalog if c[CAT_KEY] != self._edit_med_key
                ]
                catalog.append(new_entry)
                self._update_data({ATTR_CATALOG: catalog})
                self._edit_med_key = None
                return await self.async_step_manage_medications(None)

        schema = vol.Schema(
            {
                vol.Required(CAT_DISPLAY, default=current[CAT_DISPLAY]): str,
                vol.Required(CAT_RXNORM, default=current[CAT_RXNORM]): str,
                vol.Optional(
                    CAT_FORMULATION,
                    default=current.get(CAT_FORMULATION, ""),
                ): formulation_selector(),
                vol.Optional(
                    CAT_DOSE_TEXT, default=current.get(CAT_DOSE_TEXT, "1 dose")
                ): str,
                vol.Optional(
                    CAT_MAX_DOSES_24H,
                    default=current.get(CAT_MAX_DOSES_24H, 5),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=24, step=1)
                ),
                vol.Optional(
                    CAT_MIN_SPACING_H,
                    default=current.get(CAT_MIN_SPACING_H, 4),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=24, step=1)
                ),
            }
        )
        return self.async_show_form(
            step_id="edit_medication_detail",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "med_name": current[CAT_DISPLAY],
            },
        )

    async def async_step_remove_medication(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Remove catalog entries; prunes patient assignments using them."""
        catalog = self.entry.data.get(ATTR_CATALOG) or []
        if not catalog:
            return self.async_abort(reason="no_medications")
        if user_input is not None:
            removed = set(user_input.get("keys", []))
            catalog = [c for c in catalog if c[CAT_KEY] not in removed]
            patients = []
            for p in self.entry.data.get(CONF_PATIENTS, []):
                q = dict(p)
                q[ATTR_MEDICATIONS] = [
                    m for m in p.get(ATTR_MEDICATIONS, []) if m["key"] not in removed
                ]
                patients.append(q)
            self._update_data(
                {
                    ATTR_CATALOG: catalog,
                    CONF_PATIENTS: patients,
                }
            )
            return await self.async_step_manage_medications(None)

        options = {c[CAT_KEY]: c[CAT_DISPLAY] for c in catalog}
        return self.async_show_form(
            step_id="remove_medication",
            data_schema=vol.Schema(
                {vol.Optional("keys", default=[]): multi_select(options)}
            ),
        )

    # Settings -------------------------------------------------------------
    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Fever threshold, episode gap, temperature display unit."""
        data = self.entry.data
        if user_input is not None:
            self._update_data(
                {
                    CONF_FEVER_THRESHOLD: float(
                        user_input.get(
                            CONF_FEVER_THRESHOLD, DEFAULT_FEVER_THRESHOLD
                        )
                    ),
                    CONF_EPISODE_GAP_H: float(
                        user_input.get(CONF_EPISODE_GAP_H, DEFAULT_EPISODE_GAP_H)
                    ),
                    CONF_TEMP_UNIT: user_input.get(CONF_TEMP_UNIT, TEMP_UNIT_SYSTEM),
                }
            )
            return await self.async_step_init(None)

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_FEVER_THRESHOLD,
                    default=data.get(CONF_FEVER_THRESHOLD, DEFAULT_FEVER_THRESHOLD),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=35.0, max=43.0, step=0.1)
                ),
                vol.Optional(
                    CONF_EPISODE_GAP_H,
                    default=data.get(CONF_EPISODE_GAP_H, DEFAULT_EPISODE_GAP_H),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1.0, max=72.0, step=1.0)
                ),
                vol.Optional(
                    CONF_TEMP_UNIT,
                    default=data.get(CONF_TEMP_UNIT, TEMP_UNIT_SYSTEM),
                ): single_select(
                    {
                        TEMP_UNIT_SYSTEM: "System default",
                        "°C": "Celsius (°C)",
                        "°F": "Fahrenheit (°F)",
                    }
                ),
            }
        )
        return self.async_show_form(step_id="settings", data_schema=schema)
