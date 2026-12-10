"""RxNav (NLM) lookup helper: NDC -> RxCUI, and drug-name search.

Used by the options flow's Add-a-custom-medication path so users never
hand-type RxCUIs: they read the NDC off the bottle, or search by name.
RxNav is a free public API, no key, no auth.
Docs: https://lhncbc.nlm.nih.gov/RxNav-APIs.html
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

RXNAV_BASE = "https://rxnav.nlm.nih.gov/REST"
RXNAV_TIMEOUT_SECONDS = 10


class RxNavError(Exception):
    """Raised when RxNav is unreachable or returns an unusable response."""


async def _async_get_json(session: aiohttp.ClientSession, path: str) -> dict[str, Any]:
    """GET a RxNav endpoint, raising RxNavError on any failure."""
    url = f"{RXNAV_BASE}{path}"
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=RXNAV_TIMEOUT_SECONDS)
        ) as resp:
            if resp.status != 200:
                raise RxNavError(f"RxNav returned HTTP {resp.status} for {path}")
            return await resp.json(content_type=None)
    except (TimeoutError, asyncio.TimeoutError):
        raise RxNavError("RxNav timed out") from None
    except aiohttp.ClientError as err:
        raise RxNavError(f"Could not reach RxNav: {err}") from err


def _candidate(rxnorm: str, raw: dict[str, Any]) -> dict[str, str] | None:
    """Flatten one RxNav concept into {rxcui, name, tty}, tolerating gaps."""
    rxcui = str(raw.get("rxcui") or rxnorm).strip()
    name = str(raw.get("name") or raw.get("synonym") or "").strip()
    tty = str(raw.get("tty") or "").strip()
    if not rxcui.isdigit() or not name:
        return None
    return {"rxcui": rxcui, "name": name, "tty": tty}


async def _async_concept_properties(
    session: aiohttp.ClientSession, rxcui: str
) -> dict[str, str] | None:
    """Fetch name + tty for one RxCUI via /rxcui/<id>/properties.json."""
    payload = await _async_get_json(session, f"/rxcui/{rxcui}/properties.json")
    raw = payload.get("properties") or {}
    return _candidate(rxcui, raw)


async def async_lookup_ndc(
    session: aiohttp.ClientSession, ndc: str
) -> list[dict[str, str]]:
    """NDC (hyphenated or 11-digit) -> candidate RxCUI concepts.

    A single NDC normally maps to exactly one product, but crosswalks can
    surface related concepts — the caller presents every candidate and
    lets the user confirm, never auto-trusting the first hit.
    Endpoint: /rxcui.json?idtype=NDC&id=<ndc>
    """
    ndc = ndc.strip()
    payload = await _async_get_json(session, f"/rxcui.json?idtype=NDC&id={ndc}")
    group = ((payload.get("idGroup") or {}).get("rxnormId")) or []

    candidates: list[dict[str, str]] = []
    seen: set[str] = set()
    for rxnorm in group:
        info = await _async_concept_properties(session, str(rxnorm))
        if info and info["rxcui"] not in seen:
            seen.add(info["rxcui"])
            candidates.append(info)
    # If property lookup failed entirely, still offer bare RxCUIs
    if not candidates:
        for rxnorm in group:
            if str(rxnorm).isdigit() and str(rxnorm) not in seen:
                seen.add(str(rxnorm))
                candidates.append(
                    {"rxcui": str(rxnorm), "name": "(unknown name)", "tty": ""}
                )
    return candidates


async def async_search_by_name(
    session: aiohttp.ClientSession, name: str
) -> list[dict[str, str]]:
    """Free-text drug-name search -> candidate RxCUI concepts.

    Uses /drugs.json?name=<term>, which returns RxNav's normalized concept
    groups with name, synonym, and tty. Duplicates (same RxCUI via synonym
    and base name) are collapsed.
    """
    from urllib.parse import quote

    term = name.strip()
    payload = await _async_get_json(session, f"/drugs.json?name={quote(term)}")
    groups = ((payload.get("drugGroup") or {}).get("conceptGroup")) or []

    candidates: list[dict[str, str]] = []
    seen: set[str] = set()
    for group in groups:
        concepts = group.get("conceptProperties") or []
        for raw in concepts:
            info = _candidate("", raw)
            if info and info["rxcui"] not in seen:
                seen.add(info["rxcui"])
                candidates.append(info)
    return candidates
