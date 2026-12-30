"""Formulation -> MDI icon mapping (presentation only).

Single source for buttons and sensors so they can never disagree.
Logic (guardrails, writes) NEVER reads formulation; this file is the
only consumer. Unknown values fall back to the neutral mdi:medication,
so hand-edited entry data cannot break rendering.
"""
from __future__ import annotations

from .const import FORMULATION_ICONS


def med_icon(formulation: str | None) -> str:
    """Resolve an icon for a formulation string ('' / None / unknown ->
    mdi:medication)."""
    return FORMULATION_ICONS.get((formulation or "").strip().lower(), "mdi:medication")
