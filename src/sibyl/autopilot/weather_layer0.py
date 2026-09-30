"""Weather's Layer 0 as ONE paired snapshot (RSI S3, design v3.2.1 §4, ruling 1).

The generic canary compares two separately looked-up metrics. For weather that cannot
work: the θ and the parent have no per-model metric file, and two reads of the
tournament state could straddle a round. So Layer 0 for weather is ONE read of the
weather venue tournament state (:data:`sibyl.research.tournament.WEATHER_VENUE_STATE_PATH`),
and θ's LATEST COUNTED round in it (the tournament's own ``_round_counts``: forward of
the registration, under θ's registered digest). Its shadow side is the round's ``ic``
(the tournament's 1 − event-weighted Brier), its prod side ``1 − paired.baseline_brier``
(the parent on the SAME events, with the same weighting, by construction), and its
identity (``round_at``, ``predictor_digest``, the event count), all from that one read.

Every way the snapshot can be unusable is a named :class:`Layer0Hold`. It never falls
back to an older round when the latest counted one is unusable: an unscored latest round
(a FAIL-CLOSED week) holds, as it ends a lead streak in the tournament.

Callers: the single-look canary's Edge A asks for PRESENCE only (``not_before=None``);
Lane P's read-only readiness report passes the entry + 7 days (ruling Q4). This module
never writes, and the generic ``metric_lookup`` is never called for weather (N6: no
``canary_metric`` rename, weather keeps ``ic``).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.models.registry import ModelEntry

logger = logging.getLogger(__name__)

#: A snapshot older than this is stale: older than the latest WEEKLY round should be.
LAYER0_MAX_AGE = timedelta(days=8)


@dataclass(frozen=True)
class Layer0Snapshot:
    """θ's latest counted round, both sides paired on its events."""

    round_at: str
    predictor_digest: str
    n_events: int
    #: θ's round ``ic``: 1 − the event-weighted Brier.
    shadow: float
    #: The parent on the same events: 1 − ``paired.baseline_brier``.
    prod: float

    @property
    def beats_parent(self) -> bool:
        return self.shadow > self.prod

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_at": self.round_at,
            "predictor_digest": self.predictor_digest,
            "n_events": self.n_events,
            "shadow": self.shadow,
            "prod": self.prod,
            "beats_parent": self.beats_parent,
        }


@dataclass(frozen=True)
class Layer0Hold:
    """Why there is no usable snapshot, named."""

    code: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "reason": self.reason}


def _utc(value: Any) -> datetime | None:
    try:
        instant = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return instant if instant.tzinfo is not None else None


def weather_layer0_snapshot(
    theta: ModelEntry,
    *,
    not_before: datetime | None,
    now: datetime,
    state_path: Path | None = None,
) -> Layer0Snapshot | Layer0Hold:
    """θ's Layer-0 snapshot, or the named hold. ONE read of the state file.

    ``not_before``: the latest counted round must be at or after it (``round_at ≥
    not_before``), else ``layer0_no_round_after_entry``. ``state_path`` defaults to the
    tournament's :data:`~sibyl.research.tournament.WEATHER_VENUE_STATE_PATH`, read at
    call time.
    """
    from sibyl.research import tournament as tournament_mod

    path = Path(state_path or tournament_mod.WEATHER_VENUE_STATE_PATH)
    name = theta.model_id
    try:
        # One construction = one TournamentState.load: every field below comes from it.
        tour = tournament_mod.WeatherTournament(state_path=path)
        counted = [
            (at, i, r)
            for i, r in enumerate(tour._recorded_rounds(name))
            if tour._round_counts(r) and (at := _utc(r.round_at)) is not None
        ]
    except Exception as exc:  # noqa: BLE001 — an unreadable state is a hold, never a pass
        logger.error("weather Layer 0: %s is unreadable", path, exc_info=True)
        return Layer0Hold(
            "layer0_unreadable", f"the weather tournament state {path} is unreadable: {exc!r}"
        )
    if not counted:
        return Layer0Hold("layer0_no_round", f"{name} has no counted round in {path}")
    # The LATEST counted round by round_at; a tie goes to the later record.
    at, _, latest = max(counted, key=lambda c: (c[0], c[1]))
    if not_before is not None and at < not_before:
        return Layer0Hold(
            "layer0_no_round_after_entry",
            f"{name}'s latest counted round is at {latest.round_at}, before "
            f"{not_before.isoformat()}",
        )
    if latest.ic is None or latest.predictor_digest is None:
        return Layer0Hold(
            "layer0_unscored",
            f"{name}'s latest counted round ({latest.round_at}) is unscored; an older "
            "round is never used instead",
        )
    registered = (theta.metrics or {}).get("config_hash")
    if latest.predictor_digest != registered:
        return Layer0Hold(
            "layer0_digest_mismatch",
            f"{name}'s round carries digest {latest.predictor_digest!r}, but its registry "
            f"row is θ {registered!r}",
        )
    if at < now - LAYER0_MAX_AGE:
        return Layer0Hold(
            "layer0_stale",
            f"{name}'s latest counted round ({latest.round_at}) is older than "
            f"{LAYER0_MAX_AGE.days} days",
        )
    paired = latest.paired
    events = paired.get("events") if isinstance(paired, dict) else None
    baseline = paired.get("baseline_brier") if isinstance(paired, dict) else None
    if not isinstance(events, list) or not events or baseline is None:
        return Layer0Hold(
            "layer0_unpaired",
            f"{name}'s round {latest.round_at} carries no paired baseline on ≥1 event",
        )
    try:
        shadow, prod = float(latest.ic), 1.0 - float(baseline)
    except (TypeError, ValueError):
        return Layer0Hold("layer0_unpaired", f"{name}'s round {latest.round_at}: not numbers")
    if not (math.isfinite(shadow) and math.isfinite(prod)):
        return Layer0Hold(
            "layer0_nonfinite",
            f"{name}'s round {latest.round_at}: shadow {shadow!r}, prod {prod!r}",
        )
    return Layer0Snapshot(
        round_at=latest.round_at,
        predictor_digest=latest.predictor_digest,
        n_events=len(events),
        shadow=shadow,
        prod=prod,
    )
