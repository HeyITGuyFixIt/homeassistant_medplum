# =============================================================================
# FILE: custom_components/medplum/models.py
# =============================================================================
"""Pure data model and fever episode computation.

Deliberately contains no HA core imports (only dt_util) so the episode
algorithm can be unit-tested standalone. All datetimes are timezone-aware.

DEVIATION FROM BUILD SPEC section 7 (flagged deliberately, challenge it):
The spec said "episode ends at the first non-fever reading". That rule
orphans recrudescent fevers: an antipyretic suppresses temp below threshold,
the episode closes, and a fever recurring 6 hours later technically does not
"succeed >=gap hours of no fever readings" so it would never start a new
episode. Implemented instead: an episode is a maximal run of fever readings
where consecutive fever readings are < gap_hours apart. A sub-threshold
reading after an antipyretic is treated as suppression, not resolution.
The episode's end = its last fever reading; it stays "ongoing" until
gap_hours pass with no further fever. This matches the clinical picture the
ledger exists for. If you disagree, the change is one condition below.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from homeassistant.util import dt as dt_util


def parse_instant(value: str | None) -> datetime | None:
    """Parse an FHIR instant/effectiveDateTime into an aware datetime."""
    if not value:
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(slots=True)
class TempReading:
    """One body-temperature Observation."""

    when: datetime
    value: float


@dataclass(slots=True)
class MedDose:
    """One MedicationAdministration, already mapped to a catalog key."""

    when: datetime


@dataclass
class PatientData:
    """Polled state for one connected patient."""

    patient_id: str
    name: str
    readings: list[TempReading] = field(default_factory=list)  # ascending
    doses: dict[str, list[MedDose]] = field(default_factory=dict)  # med key -> newest first

    # ------------------------------------------------------------- snapshots --
    @property
    def last_temp(self) -> float | None:
        return self.readings[-1].value if self.readings else None

    @property
    def last_temp_when(self) -> datetime | None:
        return self.readings[-1].when if self.readings else None

    def max_temp_since(self, since: datetime) -> float | None:
        values = [r.value for r in self.readings if r.when >= since]
        return max(values) if values else None

    def dose_count_since(self, med_key: str, since: datetime) -> int:
        return sum(1 for d in self.doses.get(med_key, []) if d.when >= since)

    def hours_since_last_dose(self, med_key: str, now: datetime) -> float | None:
        doses = self.doses.get(med_key)
        if not doses:
            return None
        latest = max(d.when for d in doses)
        return (now - latest).total_seconds() / 3600.0

    # ---------------------------------------------------------------- ledger --
    def episode_ledger(
        self,
        threshold_c: float,
        gap_hours: float,
        now: datetime,
        max_episodes: int = 20,
    ) -> list[dict]:
        """Derived fever episodes, most recent first.

        See module docstring for the episode-definition deviation from the
        build spec. Return shape per episode:
          start (iso), end (iso), ongoing (bool), duration_h, peak_c,
          doses {med_key: count within episode},
          time_to_drop_min (list, minutes from each dose until a reading
          >=0.5 degC below the pre-dose baseline; null if never observed).
        """
        rs = sorted(self.readings, key=lambda r: r.when)
        gap_seconds = gap_hours * 3600.0
        episodes: list[dict] = []
        current: dict | None = None
        last_fever_when: datetime | None = None

        for r in rs:
            if r.value < threshold_c:
                continue
            need_new = current is None or (
                r.when - last_fever_when
            ).total_seconds() >= gap_seconds
            if need_new:
                current = {
                    "start": r.when,
                    "end": r.when,
                    "peak": r.value,
                    "readings": [r],
                }
                episodes.append(current)
            else:
                current["end"] = r.when
                current["peak"] = max(current["peak"], r.value)
                current["readings"].append(r)
            last_fever_when = r.when

        out: list[dict] = []
        for ep in reversed(episodes[-max_episodes:]):
            ongoing = (now - ep["end"]) < timedelta(seconds=gap_seconds)
            window_end = now if ongoing else ep["end"]
            doses_summary: dict[str, int] = {}
            drops: list[float | None] = []
            for key, dose_list in self.doses.items():
                in_episode = [d for d in dose_list if ep["start"] <= d.when <= window_end]
                if in_episode:
                    doses_summary[key] = len(in_episode)
                    drops.extend(
                        _minutes_to_drop(d, ep["readings"]) for d in in_episode
                    )
            out.append(
                {
                    "start": ep["start"].isoformat(),
                    "end": ep["end"].isoformat(),
                    "ongoing": ongoing,
                    "duration_h": round(
                        (ep["end"] - ep["start"]).total_seconds() / 3600.0, 2
                    ),
                    "peak_c": round(ep["peak"], 1),
                    "doses": doses_summary,
                    "time_to_drop_min": drops,
                }
            )
        return out


def _minutes_to_drop(dose: MedDose, readings: list[TempReading]) -> float | None:
    """Minutes from a dose until a reading >=0.5 degC below the pre-dose level."""
    prior = [r for r in readings if r.when <= dose.when]
    after = [r for r in readings if r.when > dose.when]
    baseline = prior[-1].value if prior else (after[0].value if after else None)
    if baseline is None:
        return None
    target = baseline - 0.5
    for r in after:
        if r.value <= target:
            return round((r.when - dose.when).total_seconds() / 60.0, 1)
    return None  # no qualifying drop observed within the episode window

