"""Pure data models and derivation logic. No Home Assistant imports.

This module is deliberately dependency-free so the episode algorithm and
guardrail math can be unit-tested standalone.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

_LOGGER = logging.getLogger(__name__)


def _retired(resource: dict[str, Any]) -> bool:
    """True when the resource is retired from the clinical record.

    Only 'entered-in-error' (the soft-delete target) counts. Valid FHIR
    statuses (final/completed/stopped/etc.) all count as live; resources
    without a status are live (our write path doesn't always set one).
    """
    return (resource.get("status") or "").lower() == "entered-in-error"


def parse_instant(value: Any) -> datetime | None:
    """Parse an ISO-8601 datetime from FHIR; None on missing/unparseable.

    FHIR instants are RFC 3339 with offsets (2026-12-08T21:14:00-05:00).
    Naive values are rejected (assume UTC would silently skew fevers).
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt


# ----------------------------------------------------------------------
# Temperature series
# ----------------------------------------------------------------------
@dataclass
class TempReading:
    when: datetime
    value_c: float
    observation_id: str | None = None


def parse_temperature_observations(resources: list[dict[str, Any]]) -> list[TempReading]:
    """Extract (when, value_c) from polled Observation resources.

    Tolerates quoted numbers (the historical stringification bug class):
    float() accepts both "38.2" and 38.2, and we skip anything unparseable
    rather than corrupting the series.
    """
    readings: list[TempReading] = []
    for obs in resources:
        if _retired(obs):
            continue
        when = parse_instant(obs.get("effectiveDateTime"))
        if when is None:
            continue
        value = (obs.get("valueQuantity") or {}).get("value")
        if value is None:
            continue
        try:
            value_f = float(value)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Skipping Observation %s: unparseable valueQuantity.value %r",
                obs.get("id"),
                value,
            )
            continue
        readings.append(
            TempReading(
                when=when,
                value_c=value_f,
                observation_id=obs.get("id"),
            )
        )
        readings.sort(key=lambda r: r.when)
    return readings


# ----------------------------------------------------------------------
# Fever episodes
# ----------------------------------------------------------------------
@dataclass
class FeverEpisode:
    start: datetime
    end: datetime  # last fever reading in the run (NOT defervescence time)
    peak_c: float
    reading_count: int

    @property
    def duration_h(self) -> float:
        return (self.end - self.start).total_seconds() / 3600.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "peak_c": round(self.peak_c, 2),
            "duration_h": round(self.duration_h, 1),
            "readings": self.reading_count,
        }


def derive_episodes(
    readings: list[TempReading],
    threshold_c: float,
    gap_h: float,
) -> list[FeverEpisode]:
    """Episodes are maximal runs of fever readings, each less than
    `gap_h` apart.

    DEVIATION FROM ORIGINAL SPEC, deliberately: "episode ends at the first
    non-fever reading" is wrong for antipyretic-masked recrudescence — a
    fever suppressed by Tylenol would look like resolution. A dip below
    threshold inside a run does NOT close the episode; only a gap larger
    than `gap_h` without any fever reading closes it. Change the one
    condition below (fever-only runs) if you disagree.
    """
    if not readings:
        return []
    gap = timedelta(hours=gap_h)
    episodes: list[FeverEpisode] = []
    current: list[TempReading] = []
    last_fever: datetime | None = None

    for r in readings:
        is_fever = r.value_c >= threshold_c
        if is_fever:
            if last_fever is not None and (r.when - last_fever) > gap:
                episodes.append(_finish_run(current))
                current = []
            current.append(r)
            last_fever = r.when
        # non-fever readings neither open nor close episodes

    if current:
        episodes.append(_finish_run(current))
    return [e for e in episodes if e]


def _finish_run(run: list[TempReading]) -> FeverEpisode | None:
    if not run:
        return None
    return FeverEpisode(
        start=run[0].when,
        end=run[-1].when,
        peak_c=max(r.value_c for r in run),
        reading_count=len(run),
    )


# ----------------------------------------------------------------------
# Medication administrations
# ----------------------------------------------------------------------
@dataclass
class DoseRecord:
    when: datetime
    rxnorm: str
    administration_id: str | None = None
    # What the administration actually recorded (FHIR dosage block).
    # Optional + defaulted: pre-existing call sites (tests, guardrail
    # math) construct DoseRecord(when, code, id) positionally and keep
    # working unchanged.
    dose_value: float | None = None
    dose_unit: str | None = None
    dose_text: str | None = None


def parse_administrations(
    resources: list[dict[str, Any]],
    rxnorm_by_display: dict[str, str] | None = None,
) -> list[DoseRecord]:
    """Extract doses from polled MedicationAdministration resources."""
    doses: list[DoseRecord] = []
    for adm in resources:
        if _retired(adm):
            continue
        when = parse_instant(adm.get("effectiveDateTime"))
        if when is None:
            continue
        code = _rxnorm_of(adm)
        if code is None:
            continue
        dosage = adm.get("dosage") or {}
        quantity = dosage.get("dose") or {}
        dose_value: float | None = None
        if quantity.get("value") is not None:
            try:
                dose_value = float(quantity["value"])
            except (TypeError, ValueError):
                dose_value = None
        doses.append(
            DoseRecord(
                when,
                code,
                adm.get("id"),
                dose_value=dose_value,
                dose_unit=quantity.get("unit"),
                dose_text=dosage.get("text"),
            )
        )
    doses.sort(key=lambda d: d.when)
    return doses


def _rxnorm_of(administration: dict[str, Any]) -> str | None:
    concept = administration.get("medicationCodeableConcept") or {}
    for coding in concept.get("coding") or []:
        if "rxnorm" in str(coding.get("system", "")):
            return str(coding.get("code"))
    return None


def doses_in_window(
    doses: list[DoseRecord], rxnorm: str, now: datetime, hours: float
) -> list[DoseRecord]:
    """Doses of one drug within the trailing window (already sorted)."""
    cutoff = now - timedelta(hours=hours)
    return [d for d in doses if d.rxnorm == rxnorm and d.when >= cutoff]


def hours_since_last(doses: list[DoseRecord], rxnorm: str, now: datetime) -> float | None:
    """Hours since the most recent dose of one drug; None if never."""
    last = [d for d in doses if d.rxnorm == rxnorm]
    if not last:
        return None
    return (now - last[-1].when).total_seconds() / 3600.0


# ----------------------------------------------------------------------
# Guardrail verdict (shared by service handler and pre-write checks)
# ----------------------------------------------------------------------
@dataclass
class GuardrailVerdict:
    allowed: bool
    reason: str = ""

    @property
    def refusal(self) -> str | None:
        return None if self.allowed else self.reason


def evaluate_guardrail(
    doses_24h: list[DoseRecord],
    max_doses_24h: int,
    min_spacing_h: float,
    new_when: datetime,
) -> GuardrailVerdict:
    """Cap check against the trailing 24h; spacing check against the most
    recent prior dose. Backdated doses count the window ending at THEIR
    time, not now — backfilling this morning's doses can't blow a cap that
    would have been legal when given.

    SEMANTICS NOTE: the cap is a ROLLING 24h count, inclusive at both
    edges. A strict fixed-interval schedule can mathematically never
    satisfy a cap equal to its dose-per-day number: doses at T, T+12h,
    T+24h still have the T dose inside the window at T+24h. Scheduled
    medications (antibiotics) must set the cap one higher than doses/day
    (3 for BID) and let min_spacing carry the guardrail; cap==doses/day
    is only coherent for PRN meds.
    """
    window = [d for d in doses_24h if d.when <= new_when]
    if len(window) >= max_doses_24h:
        oldest = min(d.when for d in window)
        freed = oldest + timedelta(hours=24)
        return GuardrailVerdict(
            False,
            f"24h dose cap reached ({len(window)}/{max_doses_24h} doses in "
            f"the rolling window since {oldest.strftime('%a %H:%M')} — it "
            f"frees at {freed.strftime('%a %H:%M')}). For a scheduled "
            f"medication, raise the cap above doses/day and rely on the "
            f"spacing rule; use force to override",
        )
    prior = [d for d in window if d.when < new_when]
    if prior:
        spacing = (new_when - prior[-1].when).total_seconds() / 3600.0
        if spacing < min_spacing_h:
            return GuardrailVerdict(
                False,
                f"Too soon: {spacing:.1f}h since last dose "
                f"(minimum {min_spacing_h}h) — use force to override",
            )
    return GuardrailVerdict(True)
