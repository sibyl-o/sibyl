"""RSI S2': no automatic weather write into a serving tier until the book serves it.

The weather book loads its pinned ``model_dir`` (weather_v2), not the registry's
``production`` or ``paper_active`` weather row, and it cannot serve a promoted θ at all
until RSI S3. So once weather is live-gated, a live PASS followed by a canary win would
promote a θ the book never trades: the registry would name one model while another
trades (panel ruling 2026-09-26, GLM/Kimi CRITICAL). While
``domains.weather.serving.SERVES_REGISTRY_PRODUCTION`` is False the autopilot HOLDS at
every serving-tier write, archives the verdict with the hold, and warns.

Driven through the real ``canary_check`` and ``run_once``. Each non-control test fails
at a0876d413: there, a weather live PASS advances the θ to paper_active.

RSI S3a-2a moved weather's canary onto the single-look lanes
(``autopilot/single_look_canary.py``), which act on the RECORDED look-1 decision: the
canary tests below were rewritten onto them (the interlock is Edge A's step 5; Lane P has
no production write at all). ``run_once``'s tests are unchanged.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

import sibyl.autopilot.live_confirmation as lc
import sibyl.autopilot.retrain_loop as rl
from sibyl.autopilot.retrain_loop import canary_check, run_once
from sibyl.domains.weather import serving
from sibyl.models.registry import ModelRegistry

from . import test_single_look_canary as slc
from .test_canary_mandatory_no_live_gate import (
    _beats,
    _cfg,
    _entry,
    _RecordingLiveFn,
    _Spy,
    _trainer,
)
from .test_single_look_canary import _status, _world

INTERLOCK = "WEATHER SERVING INTERLOCK (RSI S3 not deployed)"


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


@pytest.fixture(autouse=True)
def _no_real_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """The single-look canary's pager never reaches a real webhook from here."""
    import sibyl.autopilot.single_look_canary as slc_mod

    monkeypatch.setattr(slc_mod, "_notify", lambda *a, **kw: True)


@pytest.fixture(autouse=True)
def _audit_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No audit write outside tmp_path (#2328), as the sibling suite enforces."""
    real = rl._append_audit

    def guarded(path, event):  # noqa: ANN001, ANN202
        assert tmp_path.resolve() in Path(path).resolve().parents, path
        return real(path, event)

    monkeypatch.setattr(rl, "_append_audit", guarded)


def _weather(registry: ModelRegistry, root: Path, *, tier: str, with_prod: bool = True) -> None:
    if with_prod:
        registry.register(_entry("weather_v2", "weather", 2, root, status="production"))
    registry.register(_entry("weather_blend_x", "weather", 1, root, status=tier, age_weeks=5))


def test_the_capability_is_off_until_rsi_s3() -> None:
    assert serving.SERVES_REGISTRY_PRODUCTION is False
    assert rl._weather_serving_interlock("weather").startswith(INTERLOCK)
    assert "will keep trading weather_v2" in rl._weather_serving_interlock("weather")
    assert rl._weather_serving_interlock("crypto") is None


# ── The canary: weather's single-look lanes (RSI S3a-2a) ────────────────────────
#
# Since S3a-2a, ``canary_check`` dispatches weather to the single-look canary
# (``autopilot/single_look_canary.py``). Its ONLY automatic write INTO a serving tier is
# Edge A (shadow → paper_active), and the interlock is Edge A's step 5; Lane P never
# writes production (graduation is operator-only). These drive the real ``canary_check``
# with the lanes' decision store (the modelled PostgreSQL of test_single_look_canary).


def _lanes_world(registry: ModelRegistry, root: Path, *, tier: str, production: bool = True):  # noqa: ANN202
    """θ in ``tier`` with a recorded look-1 PASS, and every Edge A step before the
    interlock met: the parent in production, the soak floor, a fresh Layer-0 round, an
    empty paper_active (for a shadow θ)."""
    _world(
        registry,
        root,
        production=slc.PARENT if production else None,
        shadow=slc.THETA if tier == "shadow_production" else None,
        paper_active=slc.THETA if tier == "paper_active" else None,
    )
    db = slc._Db(slc.LOOK1_AT)
    slc._prereg(db)
    slc._seed(db, "PASS")
    return db


def _canary(registry: ModelRegistry, tmp_path: Path, db, mode: str, fn=None) -> dict:  # noqa: ANN001
    return canary_check(
        "weather",
        _cfg(tmp_path, mode),
        registry,
        now=slc.LOOK1_AT,
        db=db,
        metric_lookup=_beats(slc.THETA),
        live_confirmation_fn=fn or _RecordingLiveFn(),
    )


def _moves(registry: ModelRegistry) -> list[tuple[str, str]]:
    return [(t.from_status, t.to_status) for t in registry.transitions(slc.THETA, 1)]


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh counted round of θ (Layer 0 PRESENT), in tmp_path."""
    import sibyl.research.tournament as tournament_mod

    path = tmp_path / "tournament_state_weather_venue_v3.json"
    monkeypatch.setattr(tournament_mod, "WEATHER_VENUE_STATE_PATH", path)
    slc._write_state(path, [slc._round(slc.LOOK1_AT - timedelta(days=6))])
    return path


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_a_look1_pass_does_not_advance_a_weather_shadow(
    registry: ModelRegistry, tmp_path: Path, state: Path, mode: str
) -> None:
    """Edge A: a shadow whose recorded look-1 PASSES, every other step met, would advance
    to paper_active. The interlock holds it: nothing is written, in either mode."""
    db = _lanes_world(registry, tmp_path, tier="shadow_production")
    spy = _Spy(registry)
    result = _canary(registry, tmp_path, db, mode)
    assert _status(registry, slc.THETA) == "shadow_production"
    assert spy.calls == [] and _moves(registry) == []
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "serving_interlock"), s
    assert INTERLOCK in s["reason"]


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_a_canary_win_with_a_live_pass_does_not_promote_a_weather_paper_active(
    registry: ModelRegistry, tmp_path: Path, state: Path, mode: str
) -> None:
    """The final production write: the canary metric, the live recompute and the recorded
    look-1 all say promote. There is no automatic production write for a single-look θ
    (Q1): Lane P holds ``graduation_operator_only``, capability or not."""
    db = _lanes_world(registry, tmp_path, tier="paper_active")
    spy = _Spy(registry)
    result = _canary(registry, tmp_path, db, mode)
    assert registry.get_production("weather").model_id == slc.PARENT
    assert spy.calls == [] and _moves(registry) == []
    p = result["paper_active"]
    assert (p["decision"], p["code"]) == ("hold", "graduation_operator_only"), p


def test_an_empty_weather_production_slot_is_not_filled(
    registry: ModelRegistry, tmp_path: Path, state: Path
) -> None:
    db = _lanes_world(registry, tmp_path, tier="shadow_production", production=False)
    spy = _Spy(registry)
    result = _canary(registry, tmp_path, db, "advisory")
    assert spy.calls == [] and _moves(registry) == []
    assert registry.get_production("weather") is None
    assert result["shadow"]["code"] == "no_production", result


def test_run_once_does_not_register_a_weather_candidate_as_production(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    spy = _Spy(registry)
    outcome = run_once(
        "weather",
        _cfg(tmp_path, "advisory"),
        registry,
        train_runner=_trainer(registry, tmp_path, "weather_v99", "weather"),
        backtest_runner=lambda *_: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
    )
    assert outcome.decision == "no_production_held", outcome
    assert spy.calls == [] and registry.get_production("weather") is None
    assert INTERLOCK in outcome.reason


class _VerdictFn:
    """A live_confirmation_fn returning one fixed weather verdict (passed iff a PASS)."""

    def __init__(self, verdict: str) -> None:
        self.verdict = verdict

    def __call__(self, **kw) -> lc.LiveConfirmation:  # noqa: ANN003
        return lc.LiveConfirmation(
            domain=kw["domain"],
            challenger_id=kw["challenger_id"],
            challenger_version=kw["challenger_version"],
            incumbent_id="weather_v2",
            incumbent_version=2,
            metric_kind="weather_event_brier_look1",
            verdict=self.verdict,
            stage="superiority",
            passed=self.verdict in lc._PASSING_VERDICTS,
            pre_registered=True,
            n_matched=60,
            n_dropped_universe_mismatch=0,
            mismatch_frac=0.0,
            mean_delta=0.0,
            delta_ci_low=-0.01,
            delta_ci_high=0.01,
            low_sample=False,
            min_n=60,
            superiority_n=60,
            reason=f"stub {self.verdict}",
        )


def test_with_the_capability_on_the_same_look1_pass_advances(
    registry: ModelRegistry, tmp_path: Path, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interlock is the ONLY thing holding: with the capability on (what RSI S3d sets),
    the same recorded PASS advances the shadow to paper_active, by conditional
    transition."""
    monkeypatch.setattr(serving, "SERVES_REGISTRY_PRODUCTION", True)
    db = _lanes_world(registry, tmp_path, tier="shadow_production")
    result = _canary(registry, tmp_path, db, "mandatory")
    assert _moves(registry) == [("shadow_production", "paper_active")]
    assert result["shadow"]["decision"] == "advanced", result


def _unimportable(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    import sibyl.domains.weather as weather_pkg

    monkeypatch.delattr(weather_pkg, "serving")
    monkeypatch.setitem(sys.modules, "sibyl.domains.weather.serving", None)


@pytest.mark.parametrize(
    "fault",
    [
        lambda mp: mp.delattr(serving, "NOT_SERVED_CONSEQUENCE"),
        lambda mp: mp.delattr(serving, "SERVES_REGISTRY_PRODUCTION"),
        _unimportable,
    ],
    ids=["consequence-missing", "capability-missing", "module-unimportable"],
)
@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_a_capability_that_cannot_be_read_holds(
    registry: ModelRegistry,
    tmp_path: Path,
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault,  # noqa: ANN001
    mode: str,
) -> None:
    """Fail-closed: a fault READING the capability is not the capability. Edge A with every
    other step met holds, with the fault in its reason, and nothing is written."""
    db = _lanes_world(registry, tmp_path, tier="shadow_production")
    spy = _Spy(registry)
    fault(monkeypatch)
    result = _canary(registry, tmp_path, db, mode)
    assert spy.calls == [] and _moves(registry) == []
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "serving_interlock"), s
    assert "WEATHER SERVING INTERLOCK (capability unreadable, held)" in s["reason"]


@pytest.mark.parametrize("value", ["False", 1, None])
def test_only_a_literal_true_capability_lifts_the_hold(
    registry: ModelRegistry,
    tmp_path: Path,
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    value: object,
) -> None:
    """A truthy value that is not ``True`` (a string read from somewhere, a count) is not
    the capability RSI S3 declares."""
    monkeypatch.setattr(serving, "SERVES_REGISTRY_PRODUCTION", value)
    assert rl._weather_serving_interlock("weather").startswith(INTERLOCK)
    db = _lanes_world(registry, tmp_path, tier="shadow_production")
    result = _canary(registry, tmp_path, db, "mandatory")
    assert _moves(registry) == []
    assert result["shadow"]["code"] == "serving_interlock", result


@pytest.mark.parametrize("tier", ["paper_active", "shadow_production"])
@pytest.mark.parametrize("verdict", [lc.INSUFFICIENT, None], ids=["insufficient", "no-verdict"])
def test_in_advisory_mode_a_canary_win_without_a_recorded_pass_still_holds(
    registry: ModelRegistry, tmp_path: Path, state: Path, tier: str, verdict: str | None
) -> None:
    """Advisory mode let a canary win promote whatever the live verdict said. The lanes
    never read the mode: with NO recorded look-1, a canary win moves nothing. (Both
    recomputes here carry no comparison, so a shadow holds ``look1_unreadable``, ruling
    (b): never a verdict, and paged.)"""
    _lanes_world(registry, tmp_path, tier=tier)
    db = slc._Db(slc.LOOK1_AT)
    slc._prereg(db)
    spy = _Spy(registry)
    fn = _VerdictFn(verdict) if verdict else (lambda **kw: None)
    result = _canary(registry, tmp_path, db, "advisory", fn)
    assert spy.calls == [] and _moves(registry) == []
    lane = result["paper_active" if tier == "paper_active" else "shadow"]
    assert lane["decision"] == "hold", lane
    assert lane["code"] == ("no_look1_record" if tier == "paper_active" else "look1_unreadable"), (
        lane
    )


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_a_weather_paper_active_whose_look1_failed_is_retired(
    registry: ModelRegistry, tmp_path: Path, state: Path, mode: str
) -> None:
    """The automatic writes the interlock leaves open are OUT of a tier: a recorded look-1
    FAIL retires a paper_active θ (never into a serving tier). Exactly one conditional
    transition, to ``deprecated``; production untouched."""
    _lanes_world(registry, tmp_path, tier="paper_active")
    db = slc._Db(slc.LOOK1_AT)
    slc._seed(db, "FAIL")
    spy = _Spy(registry)
    result = _canary(registry, tmp_path, db, mode, _VerdictFn(lc.FAIL_SUPERIORITY))
    assert _moves(registry) == [("paper_active", "deprecated")]
    assert spy.calls == []
    assert registry.get_production("weather").model_id == slc.PARENT
    assert result["paper_active"]["decision"] == "demoted", result


def test_control_another_domain_is_untouched(registry: ModelRegistry, tmp_path: Path) -> None:
    """CONTROL (passes before and after): the interlock names weather only."""
    registry.register(_entry("crypto_v16b", "crypto", 16, tmp_path, status="production"))
    registry.register(
        _entry("crypto_x", "crypto", 1, tmp_path, status="shadow_production", age_weeks=5)
    )
    result = canary_check(
        "crypto",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("crypto_x"),
        live_confirmation_fn=_RecordingLiveFn(),
    )
    assert result["decision"] == "paper_active_advanced", result
