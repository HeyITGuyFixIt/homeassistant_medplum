"""Async client for the Medplum FHIR R4 API."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

from .const import (
    MAX_POLL_PAGES,
    PAGE_SIZE,
)

_LOGGER = logging.getLogger(__name__)

_TOKEN_EXPIRY_MARGIN = 60  # seconds before expiry we proactively refresh
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)


class MedplumError(Exception):
    """Base error for Medplum communication problems."""


class MedplumAuthError(MedplumError):
    """Authentication with the Medplum server failed."""


class MedplumClient:
    """Small async client: cached bearer token + FHIR search/create.

    One instance per config entry. Not thread-safe across token refreshes
    (single-flight by time check only); concurrent callers at worst trigger
    two token fetches, which Medplum tolerates. See build notes if duplicate
    token posts ever show up in logs.
    """

    def __init__(
        self,
        base_url: str,
        client_id: str,
        client_secret: str,
        session: aiohttp.ClientSession,
    ) -> None:
        # Tolerate a pasted URL with a trailing slash or /fhir/R4 suffix.
        url = base_url.rstrip("/")
        for suffix in ("/fhir/R4", "/fhir"):
            if url.endswith(suffix):
                url = url[: -len(suffix)]
        self.base_url = url
        self._client_id = client_id
        self._client_secret = client_secret
        self._session = session
        self._token: str | None = None
        self._token_expiry: float = 0.0

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------
    async def async_get_access_token(self) -> str:
        """Return a valid bearer token, refreshing if missing or expiring."""
        loop_time = asyncio.get_running_loop().time()
        if self._token and loop_time < self._token_expiry - _TOKEN_EXPIRY_MARGIN:
            return self._token

        url = f"{self.base_url}/oauth2/token"
        data = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        try:
            async with self._session.post(
                url, data=data, timeout=_REQUEST_TIMEOUT
            ) as resp:
                body = await resp.text()
                if resp.status != 200:
                    # Surface the real body: distinguishes invalid_client
                    # from Cloudflare/HTML interception and bad routes.
                    raise MedplumAuthError(
                        f"Token request failed (HTTP {resp.status}): {body[:300]}"
                    )
                try:
                    payload = _loads(body)
                except ValueError as err:
                    raise MedplumAuthError(
                        f"Token endpoint returned non-JSON (HTTP {resp.status}): "
                        f"{body[:120]}"
                    ) from err
                token = payload.get("access_token")
                expires_in = float(payload.get("expires_in", 3600))
                if not token:
                    raise MedplumAuthError("Token response missing access_token")
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MedplumAuthError(
                f"Cannot reach Medplum at {self.base_url}: {err}"
            ) from err

        self._token = str(token)
        self._token_expiry = loop_time + expires_in
        return self._token

    # ------------------------------------------------------------------
    # Core request
    # ------------------------------------------------------------------
    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        retry_on_401: bool = True,
    ) -> tuple[int, str]:
        """Perform an authenticated request; return (status, raw body).

        Raises MedplumAuthError only on unrecoverable 401. Other non-2xx
        statuses are returned to the caller — searches want to distinguish
        400s (logged, coordinator-level handling) from successes.
        """
        headers = {
            "Authorization": f"Bearer {await self.async_get_access_token()}",
            "Content-Type": "application/json",
        }
        url = f"{self.base_url}{path}"
        try:
            async with self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=_REQUEST_TIMEOUT,
            ) as resp:
                status = resp.status
                body = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MedplumError(f"Request to {url} failed: {err}") from err

        if status == 401 and retry_on_401:
            # Token rejected (expired early / revoked). Invalidate and retry once.
            self._token = None
            _LOGGER.debug("401 on %s — refreshing token and retrying once", path)
            return await self._request(
                method,
                path,
                params=params,
                json_body=json_body,
                retry_on_401=False,
            )
        return status, body

    # ------------------------------------------------------------------
    # Search (paginated)
    # ------------------------------------------------------------------
    async def async_search(
        self, resource_type: str, params: dict[str, str] | None = None
    ) -> list[dict[str, Any]]:
        """Search a resource type, following bundle pagination links.

        NOTE: date-window filtering is done CLIENT-SIDE by callers —
        Medplum does not index the `date` search parameter on
        MedicationAdministration (HTTP 400 "Unknown search parameter").
        Do not add `date` params back without checking the server version.
        """
        params = dict(params or {})
        params.setdefault("_count", str(PAGE_SIZE))

        resources: list[dict[str, Any]] = []
        next_params: dict[str, str] | None = params
        for _page in range(MAX_POLL_PAGES):
            status, body = await self._request(
                "GET", f"/fhir/R4/{resource_type}", params=next_params
            )
            if status != 200:
                raise MedplumError(
                    f"Search {resource_type} failed (HTTP {status}): {body[:300]}"
                )
            bundle = _loads_ok(body, f"search {resource_type}")
            resources.extend(bundle.get("entry", []))
            next_url = _next_link(bundle)
            if next_url is None:
                return resources
            next_params = _query_params(next_url)
        _LOGGER.warning(
            "Search %s hit the pagination cap (%d pages) — results truncated",
            resource_type,
            MAX_POLL_PAGES,
        )
        return resources

    # ------------------------------------------------------------------
    # Convenience searches
    # ------------------------------------------------------------------
    async def async_get_patients(self) -> list[dict[str, Any]]:
        """Return every Patient in the project (the client's access scope).

        Entries are `bundle.entry[].resource` dicts, not the raw searchset
        entries — returns [] when the project has no patients.
        """
        entries = await self.async_search("Patient")
        return [e["resource"] for e in entries if "resource" in e]

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    async def async_create(
        self, resource_type: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a FHIR resource; return the created body (with id)."""
        status, body = await self._request(
            "POST", f"/fhir/R4/{resource_type}", json_body=payload
        )
        if status not in (200, 201):
            raise MedplumError(
                f"Create {resource_type} failed (HTTP {status}): {body[:300]}"
            )
        return _loads_ok(body, f"create {resource_type}")

    # ------------------------------------------------------------------
    # Read / Update (Phase 2.3)
    # ------------------------------------------------------------------
    async def async_read(
        self, resource_type: str, resource_id: str
    ) -> dict[str, Any]:
        """GET one FHIR resource by id (returns {} on 404)."""
        status, body = await self._request(
            "GET", f"/fhir/R4/{resource_type}/{resource_id}"
        )
        if status == 404:
            return {}
        if status != 200:
            raise MedplumError(
                f"Read {resource_type}/{resource_id} failed "
                f"(HTTP {status}): {body[:300]}"
            )
        return _loads_ok(body, f"read {resource_type}/{resource_id}")

    async def async_update(
        self, resource_type: str, resource_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """PUT (full replace) one FHIR resource; return the updated body.

        FHIR versioning keeps prior revisions automatically - the caller
        sends the full current resource with amended fields, and Medplum
        increments meta.versionId. Amend, never construct from scratch.
        """
        status, body = await self._request(
            "PUT", f"/fhir/R4/{resource_type}/{resource_id}", json_body=payload
        )
        if status not in (200, 201):
            raise MedplumError(
                f"Update {resource_type}/{resource_id} failed "
                f"(HTTP {status}): {body[:300]}"
            )
        return _loads_ok(body, f"update {resource_type}/{resource_id}")

    async def async_close(self) -> None:
        """Nothing to close (session owned by HA), kept for symmetry."""
        return None


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _loads(body: str) -> dict[str, Any]:
    """Parse JSON; raise ValueError (caller maps to MedplumAuthError)."""
    import json

    return json.loads(body) if body else {}


def _loads_ok(body: str, what: str) -> dict[str, Any]:
    """Parse JSON; raise MedplumError on malformed payloads."""
    import json

    try:
        return json.loads(body) if body else {}
    except ValueError as err:
        raise MedplumError(f"Malformed JSON from {what}: {body[:120]}") from err


def _next_link(bundle: dict[str, Any]) -> str | None:
    """Extract the pagination `next` link from a FHIR bundle."""
    for link in bundle.get("link", []):
        if link.get("relation") == "next":
            return str(link.get("url"))
    return None


def _query_params(url: str) -> dict[str, str]:
    """Pull query params off an absolute next-link URL."""
    from urllib.parse import parse_qs, urlsplit

    query = urlsplit(url).query
    return {k: v[-1] for k, v in parse_qs(query).items()}
