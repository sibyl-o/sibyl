"""RSI S3a-2a: weather's Layer 0 as ONE paired snapshot (S3 design v3.2.1 §4).

``weather_layer0_snapshot(theta, *, not_before, now)`` reads the weather venue
tournament state ONCE and returns θ's LATEST COUNTED round (the tournament's own
``_round_counts``) as a snapshot, shadow = the round's ``ic`` (1 − event-weighted Brier),
prod = ``1 − paired.baseline_brier`` (the same events, the same weighting), and the
round's identity, all from that one read. Or it returns a named HOLD. It never falls back
to an older round when the latest counted one is unusable.

Each test fails on origin/main ``18373da37`` (no such module), except the one marked
CONTROL.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import sibyl.research.tournament as tournament_mod
from sibyl.models.registry import ModelEntry

REG = datetime(2026, 9, 28, 6, 42, tzinfo=UTC)
NOW = datetime(2026, 11, 2, 6, 0, tzinfo=UTC)
THETA = "weather_logit_blend_v1_aaaa"
DIGEST = "d" * 64
OTHER = "e" * 64


def _theta(digest: str | None = DIGEST) -> ModelEntry:
    return ModelEntry(
        model_id=THETA,
        domain="weather",
        version=1,
        path="/nonexistent",
        status="shadow_production",
        trained_at=REG.isoformat(),
        registered_at=REG.isoformat(),
        n_features=0,
        metrics={"config_hash": digest} if digest else {},
    )


def _round(
    at: datetime,
    *,
    ic: float | None = 0.81,
    digest: str | None = DIGEST,
    paired: Any = "default",
    name: str = THETA,
) -> dict[str, Any]:
    if paired == "default":
        paired = {"baseline_brier": 0.2, "events": [["E1", 0.2, 0.19, 6], ["E2", 0.2, 0.18, 6]]}
    return {
        "challenger_name": name,
        "round_at": at.isoformat(),
        "ic": ic,
        "n_observations": 2,
        "n_tickers": 2,
        "predictor_digest": digest,
        "paired": paired,
    }


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    path = tmp_path / "tournament_state_weather_venue_v3.json"
    monkeypatch.setattr(tournament_mod, "WEATHER_VENUE_STATE_PATH", path)

    def write(rounds: list[dict[str, Any]]) -> Path:
        path.write_text(
            json.dumps(
                {
                    "challengers": {
                        THETA: {
                            "name": THETA,
                            "active": True,
                            "predictor": {"family": "weather_logit_blend"},
                            "predictor_digest": DIGEST,
                            "registered_at": REG.isoformat(),
                        }
                    },
                    "rounds": rounds,
                }
            )
        )
        return path

    return write


@pytest.fixture
def snap() -> Any:
    from sibyl.autopilot.weather_layer0 import weather_layer0_snapshot

    return weather_layer0_snapshot


def _code(result: Any) -> str | None:
    return getattr(result, "code", None)


def test_the_snapshot_is_the_latest_counted_round_from_one_read(
    state: Any, snap: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = _round(NOW - timedelta(days=14), ic=0.70)
    latest = _round(NOW - timedelta(days=7), ic=0.81)
    state([latest, older])  # recorded out of order: the latest by round_at is chosen
    loads: list[Path] = []
    real = tournament_mod.TournamentState.load.__func__  # type: ignore[attr-defined]

    def counting(cls: Any, path: Path) -> Any:
        loads.append(path)
        return real(cls, path)

    monkeypatch.setattr(tournament_mod.TournamentState, "load", classmethod(counting))
    out = snap(_theta(), not_before=None, now=NOW)
    assert _code(out) is None, out
    assert out.round_at == latest["round_at"]
    assert out.predictor_digest == DIGEST
    assert out.n_events == 2
    assert out.shadow == pytest.approx(0.81)
    assert out.prod == pytest.approx(0.8)  # 1 − baseline_brier, on the same events
    assert len(loads) == 1  # shadow, prod and the round's identity from ONE read


def test_no_counted_round_holds(state: Any, snap: Any) -> None:
    state(
        [
            _round(REG - timedelta(days=1)),  # before the registration: not evidence
            _round(NOW - timedelta(days=1), name="weather_logit_blend_v1_zzzz"),
        ]
    )
    assert _code(snap(_theta(), not_before=None, now=NOW)) == "layer0_no_round"


def test_a_missing_state_file_is_no_round(state: Any, snap: Any, tmp_path: Path) -> None:
    assert _code(snap(_theta(), not_before=None, now=NOW)) == "layer0_no_round"


def test_an_unscored_latest_round_holds_and_never_falls_back(state: Any, snap: Any) -> None:
    """F8: an unscored round (a FAIL-CLOSED one: ic None, no digest) counts and ends a
    streak. If it is the latest, HOLD; an older scored round is never used instead."""
    state(
        [
            _round(NOW - timedelta(days=14), ic=0.9),
            _round(NOW - timedelta(days=7), ic=None, digest=None, paired=None),
        ]
    )
    assert _code(snap(_theta(), not_before=None, now=NOW)) == "layer0_unscored"


def test_a_newer_round_under_another_digest_is_not_counted(state: Any, snap: Any) -> None:
    """The tournament's own ``_round_counts``: a scored round must carry θ's registered
    digest, so the latest COUNTED round is the older one."""
    counted = _round(NOW - timedelta(days=7), ic=0.81)
    state([counted, _round(NOW - timedelta(days=1), ic=0.99, digest=OTHER)])
    out = snap(_theta(), not_before=None, now=NOW)
    assert _code(out) is None, out
    assert out.round_at == counted["round_at"]


def test_a_registry_theta_whose_digest_is_not_the_rounds_holds(state: Any, snap: Any) -> None:
    """The state's θ and the registry's θ must be the same θ."""
    state([_round(NOW - timedelta(days=7))])
    assert _code(snap(_theta(OTHER), not_before=None, now=NOW)) == "layer0_digest_mismatch"


@pytest.mark.parametrize(
    ("age", "code"),
    [(timedelta(days=8), None), (timedelta(days=8, seconds=1), "layer0_stale")],
)
def test_staleness_is_older_than_eight_days(
    state: Any, snap: Any, age: timedelta, code: str | None
) -> None:
    state([_round(NOW - age)])
    assert _code(snap(_theta(), not_before=None, now=NOW)) == code


@pytest.mark.parametrize(
    "paired",
    [
        None,
        {"baseline_brier": 0.2, "events": []},
        {"events": [["E1", 0.2, 0.19, 6]]},
        {"baseline_brier": 0.2},
        "not a mapping",
    ],
)
def test_an_unpaired_round_holds(state: Any, snap: Any, paired: Any) -> None:
    state([_round(NOW - timedelta(days=7), paired=paired)])
    assert _code(snap(_theta(), not_before=None, now=NOW)) == "layer0_unpaired"


@pytest.mark.parametrize(
    ("ic", "baseline"),
    [(math.nan, 0.2), (math.inf, 0.2), (0.8, math.nan), (0.8, -math.inf)],
)
def test_a_nonfinite_side_holds(state: Any, snap: Any, ic: float, baseline: float) -> None:
    state(
        [
            _round(
                NOW - timedelta(days=7),
                ic=ic,
                paired={"baseline_brier": baseline, "events": [["E1", 0.2, 0.19, 6]]},
            )
        ]
    )
    assert _code(snap(_theta(), not_before=None, now=NOW)) == "layer0_nonfinite"


@pytest.mark.parametrize(
    ("not_before", "code"),
    [
        (NOW - timedelta(days=7), None),  # round_at == not_before counts (≥)
        (NOW - timedelta(days=7) + timedelta(seconds=1), "layer0_no_round_after_entry"),
    ],
)
def test_not_before_requires_a_round_at_or_after_it(
    state: Any, snap: Any, not_before: datetime, code: str | None
) -> None:
    """The §8.1 readiness report passes entry + 7 days (ruling Q4); Edge A passes None."""
    state([_round(NOW - timedelta(days=7))])
    assert _code(snap(_theta(), not_before=not_before, now=NOW)) == code


def test_an_unreadable_state_holds(state: Any, snap: Any) -> None:
    path = state([])
    path.write_text("{not json")
    assert _code(snap(_theta(), not_before=None, now=NOW)) == "layer0_unreadable"


def test_control_the_real_autopilot_toml_validates_for_every_domain() -> None:
    """CONTROL (N6): no ``canary_metric`` rename; weather keeps ``ic``, and the real
    config validates for all 7 domains."""
    from sibyl.autopilot.retrain_loop import _VALID_CANARY_METRICS, _VALID_DOMAINS, AutopilotConfig

    cfg = AutopilotConfig.load(Path(__file__).resolve().parents[3] / "configs" / "autopilot.toml")
    for domain in sorted(_VALID_DOMAINS):
        assert cfg.for_domain(domain).canary_metric in _VALID_CANARY_METRICS, domain
    assert cfg.for_domain("weather").canary_metric == "ic"
