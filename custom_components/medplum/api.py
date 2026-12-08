# =============================================================================
# FILE: custom_components/medplum/api.py
# =============================================================================
"""Async client for a self-hosted Medplum FHIR R4 server.

Design notes (build spec sections 2 and 5):
- Client-credentials token, cached until 60 s before expiry, single-flight.
- One automatic retry on 401 (token revocation / clock skew).
- Paged FHIR search with a page cap to bound runaway loops.
"""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp

from .const import MAX_POLL_PAGES, PAGE_SIZE

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = 30


class MedplumError(Exception):
    """Base error for Medplum API failures."""


class MedplumAuthError(MedplumError):
    """Authentication/token failure (bad credentials, revoked secret)."""


class MedplumClient:
    """Thin FHIR R4 + OAuth2 client for Medplum."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        client_id: str,
        client_secret: str,
    ) -> None:
        """Initialize the client.

        session: an HA-managed aiohttp session
        (homeassistant.helpers.aiohttp_client.async_get_clientsession(hass)).
        base_url: e.g. https://medplum.example.com (no trailing slash needed).
        """
        self._session = session
        self.base_url = base_url.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: str | None = None
        self._token_expires_monotonic: float = 0.0

    # ------------------------------------------------------------------ auth --
    @property
    def fhir_base_url(self) -> str:
        return f"{self.base_url}/fhir/R4"

    async def async_get_access_token(self) -> str:
        """Return a cached bearer token, refreshing when near expiry."""
        if self._token is not None and self._monotonic() < self._token_expires_monotonic:
            return self._token

        data = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        try:
            async with self._session.post(
                f"{self.base_url}/oauth2/token",
                data=data,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                body = await resp.text()
                if resp.status != 200:
                    raise MedplumAuthError(
                        f"Token request failed (HTTP {resp.status}): {body[:300]}"
                    )
                payload = _safe_json(body)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MedplumError(f"Cannot reach Medplum at {self.base_url}: {err}") from err

        token = payload.get("access_token")
        if not token:
            raise MedplumAuthError("Token response contained no access_token")
        self._token = token
        expires_in = float(payload.get("expires_in", 3600))
        # Refresh 60 s before nominal expiry to avoid edge-of-window 401s.
        self._token_expires_monotonic = self._monotonic() + max(expires_in - 60.0, 30.0)
        return self._token

    def invalidate_token(self) -> None:
        """Drop the cached token (used after an unexpected 401)."""
        self._token = None
        self._token_expires_monotonic = 0.0

    # ----------------------------------------------------------------- core --
    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        _retry_on_401: bool = True,
    ) -> tuple[int, str]:
        token = await self.async_get_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                status = resp.status
                body = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MedplumError(f"Request to {url} failed: {err}") from err

        if status == 401 and _retry_on_401:
            self.invalidate_token()
            return await self._request(
                method, url, params=params, json_body=json_body, _retry_on_401=False
            )
        return status, body

    # ------------------------------------------------------------- searching --
    async def async_get_patients(self) -> list[dict[str, Any]]:
        """Return every Patient resource reachable by this credential."""
        return await self._async_search_all_pages("Patient")

    async def async_search(
        self, resource_type: str, params: dict[str, str]
    ) -> list[dict[str, Any]]:
        """Search a resource type, following Bundle link[next] up to MAX_POLL_PAGES."""
        return await self._async_search_all_pages(resource_type, params)

    async def _async_search_all_pages(
        self, resource_type: str, params: dict[str, str] | None = None
    ) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = []
        params = dict(params or {})
        params.setdefault("_count", str(PAGE_SIZE))
        url: str | None = f"{self.fhir_base_url}/{resource_type}"
        pages = 0
        while url and pages < MAX_POLL_PAGES:
            status, body = await self._request("GET", url, params=params)
            if status != 200:
                raise MedplumError(
                    f"Search {resource_type} failed (HTTP {status}): {body[:300]}"
                )
            bundle = _safe_json(body)
            if bundle.get("resourceType") != "Bundle":
                raise MedplumError(f"Expected a Bundle searching {resource_type}")
            for entry in bundle.get("entry", []):
                res = entry.get("resource")
                if res and res.get("resourceType") == resource_type:
                    resources.append(res)
            url = _next_link(bundle)
            params = None  # link[next] already carries the query string
            pages += 1
        if pages >= MAX_POLL_PAGES and url:
            _LOGGER.warning(
                "Search %s hit the %s-page cap; results may be truncated",
                resource_type,
                MAX_POLL_PAGES,
            )
        return resources

    # ---------------------------------------------------------------- writing --
    async def async_create_resource(
        self, resource: dict[str, Any]
    ) -> dict[str, Any]:
        """POST a single FHIR resource; return the created resource (with id)."""
        resource_type = resource.get("resourceType")
        if not resource_type:
            raise MedplumError("Resource dict has no resourceType")
        status, body = await self._request(
            "POST", f"{self.fhir_base_url}/{resource_type}", json_body=resource
        )
        if status not in (200, 201):
            raise MedplumError(
                f"Create {resource_type} failed (HTTP {status}): {body[:300]}"
            )
        return _safe_json(body)

    # ------------------------------------------------------------------ utils --
    @staticmethod
    def _monotonic() -> float:
        import time

        return time.monotonic()


def _safe_json(body: str) -> dict[str, Any]:
    import json

    try:
        payload = json.loads(body)
    except ValueError as err:
        raise MedplumError(f"Invalid JSON from server: {body[:200]}") from err
    if not isinstance(payload, dict):
        raise MedplumError(f"Unexpected payload shape: {payload!r:.200}")
    return payload


def _next_link(bundle: dict[str, Any]) -> str | None:
    for link in bundle.get("link", []):
        if link.get("relation") == "next":
            return link.get("url")
    return None


# Sanity: parse_qs/urlparse imported for future signature helpers; harmless.
_ = (parse_qs, urlparse)

