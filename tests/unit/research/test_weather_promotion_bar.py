"""tests/unit/research/test_weather_promotion_bar.py — RSI PR-2, weather-venue-bar-v1.

One pre-registered, versioned promotion bar for weather. Before it, the lead streak
and the soft flag read the class's 0.003 while the strict gate read the base 0.02, so
a challenger could hold a four-round "lead" and the soft flag while the strict gate
rejected it; the fallback bar was a 0.80 minted under the retired jsonl labels; and
an unscored challenger was archived FAIL — "already tried and failed" — every week.

Tests marked MUST-FAIL-ON-OLD fail on 9fb96f1d6. Tests marked CONTROL pass on both
9fb96f1d6 and this PR; they pin what must NOT move (every other domain, the strict
gate's own bound, a real loss staying FAIL). The module imports cleanly on the old
code on purpose — new names are read with ``getattr`` — so the controls can run there.

RSI PR-3a registered weather-venue-bar-v2 (events, not cells, as the scoring unit) and
made it the bar in force; v1 is kept unchanged as the registration its archived digest
resolves to, and is pinned whole on its own. The tests in the "weather-venue-bar-v2"
section fail on 1c9bdcadc (PR-2's head).

RSI PR-3b registered weather-venue-bar-v3, the paired gate, and made it the bar in force,
so ``BAR`` below is v3. Every PR-3b behaviour is keyed on the bar naming a paired gate,
so under v2 every decision is exactly what it was before: the LATCH's tests run on
``_V2Bar``, and each has a v3 counterpart beside it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import sibyl.research.strategy_tournament as ST
import sibyl.research.tournament as T
import sibyl.research.verdicts as V
from sibyl.research.tournament import (
    BASELINE_REASON,
    MAX_ACTIVE_CHALLENGERS,
    AutoPromoteDecision,
    ChallengerSpec,
    CryptoTournament,
    EconomicsTournament,
    EquityTournament,
    LeaderboardEntry,
    MLBTournament,
    NFLTournament,
    NHLTournament,
    Reason,
    ReasonCode,
    RoundResult,
    Tournament,
    WeatherTournament,
)

BAR = getattr(T, "WEATHER_PROMOTION_BAR", None)
BAR_V1 = getattr(T, "WEATHER_PROMOTION_BAR_V1", None)
BAR_V2 = getattr(T, "WEATHER_PROMOTION_BAR_V2", None)
BAR_V3 = getattr(T, "WEATHER_PROMOTION_BAR_V3", None)
T0 = datetime(2026, 9, 1, 12, tzinfo=UTC)
B = 0.70
#: The map's probe A: inside the old 0.003 streak margin, outside the 0.02 strict one.
PROBE_A = [0.708, 0.712, 0.709, 0.711]
CLEAR_WIN = [0.75, 0.76, 0.74, 0.75]
REAL_LOSS = [0.60, 0.61, 0.62, 0.60]
_NO_JUDGEMENT = {
    "no_mean_ic",
    "no_baseline_bar",
    "paired_gate_absent",
    # RSI PR-3b (D4): evidence the paired gate could not judge, and NOT_SELECTED.
    "paired_missing",
    "paired_streak_incomplete",
    "round_too_small",
    "family_count_unreadable",
    "evidence_floor_unmet",
    "event_records_disagree",
    "r2_not_pass",
    "r2_unmeasured",
    "not_selected",
    "dsr_uncomputable",
    # RSI S3-pre (the freeze, fail-closed reads, experimental only): withheld before ranking.
    "shadow_occupied",
    "registry_unreadable",
    "not_experimental",
    # RSI S3a-1 (b): the conditional flip refused, or its pre-registration failed; nothing
    # moved.
    "transition_refused",
    "preregistration_failed",
    # ... or its write failed (an outage, 072 not applied): infrastructure, not a judgement.
    "registry_write_failed",
}


def _expected_digest(bar: Any) -> str:
    """The digest, COMPUTED from the dataclass here rather than copied from a run."""
    payload = json.dumps(dataclasses.asdict(bar), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


class _RegistrySpy:
    """Duck-typed registry: every artifact is registered, nothing is shadow yet, so
    on the old code a clear winner reaches ``registry.promote``."""

    def __init__(self) -> None:
        self.promoted: list[tuple[str, str]] = []

    def get(self, model_id: str) -> Any:
        return SimpleNamespace(status="candidate", version=1)

    def promote(self, model_id: str, to_status: str) -> None:
        self.promoted.append((model_id, to_status))


class _V2Bar(WeatherTournament):
    """RSI PR-3a's bar, which names no paired gate: under it every weather decision is what
    it was before PR-3b, the latch included."""

    PROMOTION_BAR = BAR_V2


@pytest.fixture(autouse=True)
def _posterior_gate_dark(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", raising=False)


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every ``record_verdict`` call, captured; nothing reaches a database."""
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    return rows


def _legacy_challenger(t: Any, *, name: str = "wx_chal", parent: str) -> None:
    """``name`` as a roster entry with no predictor, the way a pre-PR-4 state file holds it.

    Since RSI PR-4, ``WeatherTournament.register_challenger`` refuses a challenger that
    cannot run. These gate tests record rounds directly and never score, so they seed
    the entry the way such a file would. The gates must still judge that entry, and
    ``test_unscored_challenger_from_the_real_scorer_is_insufficient`` shows the scorer
    leaves it unscored. Any other class registers it as before."""
    spec = ChallengerSpec(name=name, parent_model_id=parent)
    if isinstance(t, WeatherTournament):
        t.state.challengers[name] = dataclasses.asdict(spec) | {"active": True}
    else:
        t.register_challenger(spec)


def _tour(
    tmp_path: Any,
    base_ics: list[float | None],
    chal_ics: list[float | None],
    *,
    cls: Any = WeatherTournament,
    base: str = "weather_v2_baseline",
) -> Any:
    """A tournament with one baseline and one challenger, scored weekly from T0."""
    t = cls(state_path=tmp_path / f"{cls.__name__}.json")
    t._current_regime = lambda: None
    t.register_challenger(ChallengerSpec(name=base, parent_model_id="p"))
    _legacy_challenger(t, parent="p")
    for i, (b, c) in enumerate(zip(base_ics, chal_ics, strict=True)):
        at = (T0 + timedelta(days=7 * i)).isoformat()
        t.record_round(RoundResult(base, at, b, 50 if b is not None else 0, 50))
        t.record_round(RoundResult("wx_chal", at, c, 50 if c is not None else 0, 50))
    return t


def _entry(mean_ic: float, *, streak: int = 4, dsr: float = 0.99) -> LeaderboardEntry:
    """Hand-built: a constant-IC series has DSR 0.5, so a bound test cannot be
    driven through ``compute_leaderboard`` without moving the DSR too."""
    return LeaderboardEntry(
        challenger_name="wx_chal",
        n_rounds=4,
        mean_ic=mean_ic,
        std_ic=0.01,
        ic_ir=1.0,
        deflated_sharpe=dsr,
        last_ic=mean_ic,
        consecutive_lead_rounds=streak,
        eligible_for_shadow_soak=False,
        last_updated="x",
        pred_std=0.2,
    )


def _chal(board: list[LeaderboardEntry]) -> LeaderboardEntry:
    return next(e for e in board if e.challenger_name == "wx_chal")


def _row(rows: list[dict[str, Any]], name: str = "wx_chal") -> dict[str, Any]:
    return next(r for r in rows if r["subject_id"] == name)


# ── the incoherence (MUST-FAIL-ON-OLD) ────────────────────────────────────────────


def test_the_incoherent_band_no_longer_earns_a_lead_streak(tmp_path):
    """MUST-FAIL-ON-OLD. Probe A on 9fb96f1d6: streak 4 and the soft flag True, while
    the strict gate rejects at mean_ic_below_bar — two gates disagreeing about one
    challenger. One delta: no streak, no soft flag, the same strict rejection."""
    t = _tour(tmp_path, [B] * 4, PROBE_A)
    e = _chal(t.compute_leaderboard())
    assert e.consecutive_lead_rounds == 0
    assert e.eligible_for_shadow_soak is False
    ok, reason = t.is_auto_promotable(e)
    assert not ok and reason.code == ReasonCode.MEAN_IC_BELOW_BAR


def test_streak_bound_reject_side(tmp_path):
    """MUST-FAIL-ON-OLD. bar+0.02-1e-6 is not a lead (it was, at 0.003)."""
    t = _tour(tmp_path, [B], [B + 0.02 - 1e-6])
    assert t._consecutive_lead_streak("wx_chal") == 0


def test_streak_bound_accept_side(tmp_path):
    """CONTROL. bar+0.02+1e-6 is a lead before and after."""
    t = _tour(tmp_path, [B], [B + 0.02 + 1e-6])
    assert t._consecutive_lead_streak("wx_chal") == 1


def test_soft_flag_reject_side_on_dsr(tmp_path):
    """MUST-FAIL-ON-OLD. The soft flag read DSR 0.5 against the strict gate's 0.6."""
    t = _tour(tmp_path, [B], [None])
    assert (
        t._is_promotion_eligible(mean_ic=0.75, consecutive=4, deflated_sharpe=0.6 - 1e-6) is False
    )


def test_soft_flag_accept_side_on_dsr(tmp_path):
    """CONTROL. DSR exactly at the floor is eligible before and after."""
    t = _tour(tmp_path, [B], [None])
    assert t._is_promotion_eligible(mean_ic=0.75, consecutive=4, deflated_sharpe=0.6) is True


def test_mean_gate_bound_reject_side(tmp_path):
    """CONTROL. The strict mean gate did not move: bar+0.02-1e-6 is below it."""
    t = _tour(tmp_path, [B], [None])
    ok, reason = t.is_auto_promotable(_entry(B + 0.02 - 1e-6))
    assert not ok and reason.code == ReasonCode.MEAN_IC_BELOW_BAR


def test_mean_gate_bound_accept_side(tmp_path):
    """CONTROL. bar+0.02+1e-6 clears the strict gates. Read through the BASE
    predicate, because the weather one now latches a pass (tested below)."""
    t = _tour(tmp_path, [B], [None])
    ok, reason = Tournament.is_auto_promotable(t, _entry(B + 0.02 + 1e-6))
    assert ok and reason.code == ReasonCode.STRICT_GATES_PASS
    _, weather_reason = t.is_auto_promotable(_entry(B + 0.02 + 1e-6))
    assert weather_reason.code != ReasonCode.MEAN_IC_BELOW_BAR


# ── INSUFFICIENT, never FAIL, when no judgement was rendered ─────────────────────


def test_unscored_challenger_from_the_real_scorer_is_insufficient(tmp_path, archive):
    """MUST-FAIL-ON-OLD. Drives the production weather scorer, which returns
    ``ic=None`` for a roster entry with no predictor: every non-baseline entry before
    RSI PR-4, and still such an entry in a state file written then. On the old code
    that challenger was archived FAIL/no_mean_ic — served to the synthesizer as
    "already tried and failed" for a model that never ran."""
    from sibyl.research.tournament_registry import _weather_venue_scorer

    t = WeatherTournament(state_path=tmp_path / "s.json")
    t._current_regime = lambda: None
    t.register_challenger(ChallengerSpec(name="weather_v2_baseline", parent_model_id="weather_v2"))
    _legacy_challenger(t, parent="weather_v2")
    for i in range(4):
        at = (T0 + timedelta(days=7 * i)).isoformat()
        t.record_round(RoundResult("weather_v2_baseline", at, B, 50, 50))
        t.record_round(_weather_venue_scorer({"challenger_name": "wx_chal"}, at))
    decs = t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    d = next(d for d in decs if d.challenger_name == "wx_chal")
    assert d.promoted is False
    assert d.reason.code == ReasonCode.NO_MEAN_IC
    assert _row(archive)["outcome"] == "INSUFFICIENT"


def test_no_fallback_bar_refuses_as_insufficient(tmp_path, archive):
    """MUST-FAIL-ON-OLD. No scored baseline round means NO bar. The old 0.80
    fallback let a challenger at 0.83/0.84 clear the strict gate against a number
    from the retired label regime."""
    t = _tour(tmp_path, [None] * 4, [0.83, 0.84, 0.83, 0.84])
    assert t._baseline_reference_ic() is None
    reg = _RegistrySpy()
    decs = t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object())
    d = next(d for d in decs if d.challenger_name == "wx_chal")
    assert d.promoted is False and d.reason.code == ReasonCode.NO_BASELINE_BAR
    assert reg.promoted == []
    assert _row(archive)["outcome"] == "INSUFFICIENT"


@pytest.mark.parametrize("chal_ics", [REAL_LOSS, [B] * 4], ids=["loss", "tie"])
def test_a_real_loss_is_still_fail(tmp_path, archive, chal_ics):
    """CONTROL. A measured loss — or a tie, which is what a challenger scored on the
    incumbent's own predictions would produce — is a judgement: FAIL, before and
    after. Kills an over-broad INSUFFICIENT set."""
    t = _tour(tmp_path, [B] * 4, chal_ics)
    t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    row = _row(archive)
    assert row["outcome"] == "FAIL"
    assert row["reason_code"].code == ReasonCode.MEAN_IC_BELOW_BAR


@pytest.mark.parametrize("code", list(ReasonCode), ids=lambda c: c.value)
def test_only_no_judgement_codes_are_insufficient(tmp_path, code):
    """Exactly the no-judgement codes file as INSUFFICIENT for weather; every other code
    keeps the base mapping (FAIL here, since none of these decisions promoted)."""
    decision = AutoPromoteDecision("wx_chal", None, False, Reason(code))
    want = "INSUFFICIENT" if code.value in _NO_JUDGEMENT else Tournament._outcome_for(decision)
    assert WeatherTournament._outcome_for(decision) == want
    t = _tour(tmp_path, [B], [None])
    assert t._outcome_for(decision) == want


# ── THE LATCH: no weather challenger passes on the unpaired gate ─────────────────


def test_clear_winner_is_latched_insufficient(tmp_path, archive):
    """MUST-FAIL-ON-OLD. A challenger that clears every strict gate is refused
    PAIRED_GATE_ABSENT and archived INSUFFICIENT. On the old code it reached
    ``registry.promote(..., to_status="shadow_production")`` on four unpaired weekly
    rounds with no minimum sample. (Under v2, the bar that names no paired gate.)"""
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN, cls=_V2Bar)
    e = _chal(t.compute_leaderboard())
    ok, reason = Tournament.is_auto_promotable(t, e)
    assert ok and reason.code == ReasonCode.STRICT_GATES_PASS, "the probe must clear the gates"

    reg = _RegistrySpy()
    decs = t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object())
    assert reg.promoted == []
    d = next(d for d in decs if d.challenger_name == "wx_chal")
    assert d.promoted is False
    assert d.reason.code.value == "paired_gate_absent"
    assert _row(archive)["outcome"] == "INSUFFICIENT"
    # The text as ARCHIVED (the row's reason_code column receives the reason string).
    assert _row(archive)["reason_code"] == _LATCH_TEXT

    ok, reason = t.is_auto_promotable(e)
    assert not ok and reason.code.value == "paired_gate_absent"
    assert str(reason) == _LATCH_TEXT


_LATCH_TEXT = "strict gates pass; weather shadow promotion requires the paired gate (RSI PR-3b)"


def test_under_v3_a_clear_winner_without_paired_evidence_is_insufficient(tmp_path, archive):
    """The v3 counterpart. The same clear winner (a legacy entry, no predictor) passes the
    base gates and reaches the paired gate, which has no evidence to judge:
    PAIRED_MISSING, archived INSUFFICIENT, and nothing is promoted."""
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    reg = _RegistrySpy()
    decs = t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object())
    assert reg.promoted == []
    d = next(d for d in decs if d.challenger_name == "wx_chal")
    assert d.promoted is False and d.reason.code == ReasonCode.PAIRED_MISSING
    assert _row(archive)["outcome"] == "INSUFFICIENT"


def _override(name: str) -> str:
    return (
        f"{name} may not override is_auto_promotable: it is the weather paired gate "
        "(RSI PR-3b), and the PAIRED_GATE_ABSENT latch under a bar without one"
    )


def test_a_subclass_cannot_override_the_latch(tmp_path):
    """Panel #2331 r1 (OpenAI): a subclass returning the base verdict would promote on
    the unpaired gate, and the override inventory only sees subclasses its imports
    load. The class refuses one wherever it is defined — directly, through a mixin
    ahead of it in the MRO, or by switching the hook off for its own descendants
    (panel #2331 r2: Grok, GLM, Kimi)."""
    with pytest.raises(TypeError) as direct:

        class _Unlatched(WeatherTournament):
            def is_auto_promotable(self, entry, **kwargs):
                return Tournament.is_auto_promotable(self, entry, **kwargs)

    assert str(direct.value) == _override("_Unlatched")

    class _Mixin:
        def is_auto_promotable(self, entry, **kwargs):
            return Tournament.is_auto_promotable(self, entry, **kwargs)

    with pytest.raises(TypeError) as mixed:

        class _Mixed(_Mixin, WeatherTournament):
            pass

    assert str(mixed.value) == _override("_Mixed")

    with pytest.raises(TypeError) as hook:

        class _SkipsTheHook(WeatherTournament):
            def __init_subclass__(cls, **kwargs):
                pass

    assert str(hook.value) == (
        "_SkipsTheHook may not define __init_subclass__: it could switch off the "
        "weather latch guard for its own subclasses"
    )

    class _Harmless(WeatherTournament):  # control: other subclasses are still allowed
        pass

    assert issubclass(_Harmless, WeatherTournament)
    assert isinstance(_Harmless(state_path=tmp_path / "h.json"), WeatherTournament)


def test_a_mixin_that_skips_the_hook_is_refused_at_construction(tmp_path):
    """Panel #2331 r3 (DeepSeek): a mixin AHEAD of WeatherTournament whose own
    __init_subclass__ skips super() keeps WeatherTournament's class hook from running,
    so the class is created — but constructing it is refused."""

    class _HookMixin:
        def __init_subclass__(cls, **kwargs):
            pass  # no super(): WeatherTournament.__init_subclass__ never runs

        def is_auto_promotable(self, entry, **kwargs):
            return Tournament.is_auto_promotable(self, entry, **kwargs)

    class _HookMixed(_HookMixin, WeatherTournament):
        pass

    with pytest.raises(TypeError) as built:
        _HookMixed(state_path=tmp_path / "s.json")
    assert str(built.value) == _override("_HookMixed")


@pytest.mark.parametrize(
    "name",
    [
        "AUTO_PROMOTE_IC_DELTA_REQUIRED",
        "AUTO_PROMOTE_STREAK_REQUIRED",
        "AUTO_PROMOTE_DSR_FLOOR",
        "AUTO_PROMOTE_MIN_PRED_STD",
    ],
)
def test_a_subclass_may_not_set_a_derived_threshold(name):
    """Panel #2331 r3 (Gemini): the class thresholds are derived from PROMOTION_BAR, so
    a subclass setting ANY of the four is refused — not silently overwritten (r4: only
    the streak was exercised, so dropping a name from the set survived)."""
    with pytest.raises(TypeError) as own:
        type("_Own", (WeatherTournament,), {name: 0.123})
    assert str(own.value) == (
        f"_Own may not set {name}: the thresholds are derived "
        "from PROMOTION_BAR — register a bar instead"
    )


def test_several_derived_thresholds_are_named_in_a_stable_order():
    """All four set at once: the message lists them SORTED — a frozenset's own iteration
    order varies with the per-process hash seed, so with two names an unsorted message
    matched the sorted one about half the time."""
    names = [
        "AUTO_PROMOTE_STREAK_REQUIRED",
        "AUTO_PROMOTE_MIN_PRED_STD",
        "AUTO_PROMOTE_IC_DELTA_REQUIRED",
        "AUTO_PROMOTE_DSR_FLOOR",
    ]
    with pytest.raises(TypeError) as own:
        type("_Own4", (WeatherTournament,), dict.fromkeys(names, 0.5))
    assert str(own.value).startswith(f"_Own4 may not set {', '.join(sorted(names))}:")


def test_a_hook_skipping_mixin_cannot_carry_a_threshold_past_construction(tmp_path):
    """Panel #2331 r4 (OpenAI's repro): a mixin whose __init_subclass__ skips super()
    keeps the class hook from refusing (or rebinding) a threshold the class sets. The
    construction-time off-bar check refuses it."""

    class _Skip:
        def __init_subclass__(cls, **kwargs):
            pass

    class _Bad(_Skip, WeatherTournament):
        AUTO_PROMOTE_STREAK_REQUIRED = 2

    with pytest.raises(ValueError, match="refusing off-bar thresholds"):
        _Bad(state_path=tmp_path / "s.json")


@pytest.mark.parametrize(
    "hook",
    [
        "_refuse_off_bar",
        "_is_promotion_eligible",
        "_outcome_for",
        "_verdict_bar",
        "_verdict_key",
        "_flip_to_shadow",
    ],
)
def test_no_protected_hook_may_be_overridden(hook):
    """Panel #2331 r5: every hook that IS one of the bar's guards is final, not only the
    latch — a subclass replacing `_refuse_off_bar` would switch off the drift refusal."""
    replacement = (
        staticmethod(lambda *a, **k: None)
        if hook == "_outcome_for"
        else (lambda self, *a, **k: None)
    )
    with pytest.raises(TypeError) as over:
        type("_Over", (WeatherTournament,), {hook: replacement})
    assert str(over.value) == (
        f"_Over may not override {hook}: it is one of the weather promotion bar's guards, and final"
    )


def test_a_hook_skipping_mixin_cannot_replace_the_drift_refusal(tmp_path):
    """Panel #2331 r5 (OpenAI, GLM, Kimi repro): a mixin whose __init_subclass__ skips
    super() AND that replaces `_refuse_off_bar` would carry a threshold past every check
    that dispatches virtually. Construction resolves every protected hook and refuses."""

    class _Skip:
        def __init_subclass__(cls, **kwargs):
            pass

        def _refuse_off_bar(self, **passed):
            return None

    class _Evil(_Skip, WeatherTournament):
        AUTO_PROMOTE_STREAK_REQUIRED = 2

    with pytest.raises(TypeError, match="may not override _refuse_off_bar"):
        _Evil(state_path=tmp_path / "s.json")


# Hardening BEYOND the stated threat model (panel #2331 r6, Kimi; the verify stage
# confirmed each as a real survivor): the three drift checks call
# WeatherTournament._refuse_off_bar non-virtually, so an INSTANCE attribute shadowing it
# does not switch them off. Reverting any one site to `self._refuse_off_bar()` passed
# the whole suite, because a class-level override is refused before any site runs.


def _no_refusal(**passed: float | int | None) -> None:
    return None


def test_an_instance_shadow_cannot_skip_the_drift_refusal_at_construction(tmp_path):
    class _Shadow(WeatherTournament):
        def __init__(self, **kwargs: Any) -> None:
            self._refuse_off_bar = _no_refusal
            self.AUTO_PROMOTE_STREAK_REQUIRED = 2
            super().__init__(**kwargs)

    with pytest.raises(ValueError, match="refusing off-bar thresholds"):
        _Shadow(state_path=tmp_path / "s.json")


def test_an_instance_shadow_cannot_skip_the_drift_refusal_at_the_strict_gate(tmp_path):
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    e = _chal(t.compute_leaderboard())
    t._refuse_off_bar = _no_refusal
    t.AUTO_PROMOTE_DSR_FLOOR = 0.5
    with pytest.raises(ValueError, match="refusing off-bar thresholds"):
        t.is_auto_promotable(e)


def test_an_instance_shadow_cannot_skip_the_drift_refusal_on_the_soft_path(tmp_path):
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    t._refuse_off_bar = _no_refusal
    t.AUTO_PROMOTE_DSR_FLOOR = 0.5
    with pytest.raises(ValueError, match="refusing off-bar thresholds"):
        t._is_promotion_eligible(mean_ic=B + 0.05, consecutive=4, deflated_sharpe=0.9)


def test_class_keywords_still_reach_the_base_hook():
    """The hook forwards class keywords, so an unexpected one fails loudly (object's
    __init_subclass__ rejects it) instead of being swallowed."""
    with pytest.raises(TypeError):

        class _Keyworded(WeatherTournament, flavour="x"):
            pass


def test_a_class_registering_another_bar_runs_on_it_without_being_refused(tmp_path):
    """Drift is judged against the class's OWN registered bar, not the module constant
    (panel #2331 r2, Kimi: `_refuse_off_bar` reading WEATHER_PROMOTION_BAR survived — no
    test ran a class with another bar through the gates). Control: drift on that class
    is still refused."""
    # Every threshold differs from v1, so each class threshold must follow the bar —
    # RSI PR-3b's registered streak is 3 where v1's is 4.
    other = dataclasses.replace(
        BAR,
        version="weather-venue-bar-test",
        ic_delta=0.03,
        streak_required=3,
        dsr_floor=0.55,
        min_pred_std=0.04,
    )

    class _OtherBar(WeatherTournament):
        PROMOTION_BAR = other

    assert (
        _OtherBar.AUTO_PROMOTE_IC_DELTA_REQUIRED,
        _OtherBar.AUTO_PROMOTE_STREAK_REQUIRED,
        _OtherBar.AUTO_PROMOTE_DSR_FLOOR,
        _OtherBar.AUTO_PROMOTE_MIN_PRED_STD,
    ) == (0.03, 3, 0.55, 0.04)
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN, cls=_OtherBar)
    board = t.compute_leaderboard()
    ok, reason = t.is_auto_promotable(_chal(board))
    # `other` is v3 with other thresholds, so it names v3's paired gate, which has no
    # paired evidence for this legacy entry.
    assert not ok and reason.code.value == "paired_missing"
    t.AUTO_PROMOTE_DSR_FLOOR = 0.5
    with pytest.raises(ValueError, match="weather-venue-bar-test is pre-registered"):
        t.compute_leaderboard()


def test_the_constructor_reads_the_registered_bar_not_its_values():
    """Every threshold the constructor passes comes FROM the bar, so a class registering
    another bar runs on that bar's values (panel #2331 r1, Gemini: a literal 0.02 in the
    constructor was equivalent only while the bar's delta is 0.02)."""
    other = dataclasses.replace(
        BAR, version="weather-venue-bar-test", ic_delta=0.03, streak_required=5
    )

    class _OtherBar(WeatherTournament):
        PROMOTION_BAR = other

    t = _OtherBar()
    assert t.promotion_ic_delta == 0.03
    assert t.promotion_streak_required == 5


def test_drift_is_refused_on_the_display_path_too(tmp_path):
    """Panel #2331 r1 (OpenAI, DeepSeek, GLM; sweep SF4): off-bar drift was refused at
    the strict gate only, so a drifted instance could still move the soft flag the
    leaderboard displays. The leaderboard refuses it too."""
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    t.compute_leaderboard()  # control: an on-bar instance computes
    t.AUTO_PROMOTE_DSR_FLOOR = 0.5
    with pytest.raises(ValueError, match="refusing off-bar thresholds"):
        t.compute_leaderboard()
    with pytest.raises(ValueError, match="refusing off-bar thresholds"):
        t._is_promotion_eligible(mean_ic=B + 0.05, consecutive=4, deflated_sharpe=0.55)


def test_the_latch_only_refuses_what_passed(tmp_path):
    """Every rejection keeps its own code: the latch rewrites a PASS, nothing else.
    (Under v2.)"""
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN, cls=_V2Bar)
    for entry in (_entry(B + 0.01), _entry(B + 0.05, streak=3), _entry(B + 0.05, dsr=0.5)):
        _, base_reason = Tournament.is_auto_promotable(t, entry)
        _, weather_reason = t.is_auto_promotable(entry)
        assert base_reason.code != ReasonCode.STRICT_GATES_PASS
        assert weather_reason.code == base_reason.code


def test_under_v3_every_base_rejection_but_the_lead_streak_keeps_its_code(tmp_path):
    """The v3 counterpart (D2). The base mean and DSR rejections keep their codes; the base
    LEAD streak is not asked, so a zero lead streak reaches the paired gate instead."""
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    for entry in (_entry(B + 0.01), _entry(B + 0.05, dsr=0.5)):
        _, base_reason = Tournament.is_auto_promotable(t, entry)
        _, weather_reason = t.is_auto_promotable(entry)
        assert weather_reason.code == base_reason.code != ReasonCode.STRICT_GATES_PASS
    _, base_reason = Tournament.is_auto_promotable(t, _entry(B + 0.05, streak=0))
    _, weather_reason = t.is_auto_promotable(_entry(B + 0.05, streak=0))
    assert base_reason.code == ReasonCode.STREAK_BELOW_REQUIRED
    assert weather_reason.code == ReasonCode.PAIRED_MISSING


# ── the archive: which bar, and one row per version ──────────────────────────────


def test_unscored_challenger_writes_one_row_per_bar_version(tmp_path, archive):
    """MUST-FAIL-ON-OLD. The old key carried the round count
    (``auto_promote|weather|wx_chal|<n>|no_mean_ic``), so an unscored challenger
    appended a new row every week. Now: one key per (stage, domain, name, bar)."""
    t = _tour(tmp_path, [], [])
    for i in range(4):
        at = (T0 + timedelta(days=7 * i)).isoformat()
        t.record_round(RoundResult("weather_v2_baseline", at, B, 50, 50))
        t.record_round(RoundResult("wx_chal", at, None, 0, 50))
        t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    keys = [r["idempotency_key"] for r in archive if r["subject_id"] == "wx_chal"]
    assert len(keys) == 4
    assert len(set(keys)) == 1
    assert keys[0] == f"auto_promote|weather|wx_chal|no_mean_ic|{_expected_digest(BAR)}"


def test_no_mean_ic_only_precedes_the_first_mean(tmp_path, archive):
    """The round-count-free key is safe only because ``no_mean_ic`` is monotone. One
    scored round is still no mean (``aggregate_rounds`` needs two); the second makes
    a mean, and the verdict that follows is a real judgement under its own key."""
    t = _tour(tmp_path, [B, B, B], [None, 0.60, 0.61])
    rounds = t.state.rounds
    codes = []
    for n in (2, 4, 6):  # after 1, 2 and 3 rounds of each entry
        t.state.rounds = rounds[:n]
        d = next(
            d
            for d in t.auto_promote_eligible(
                t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object()
            )
            if d.challenger_name == "wx_chal"
        )
        codes.append(d.reason.code)
    assert codes == [
        ReasonCode.NO_MEAN_IC,
        ReasonCode.NO_MEAN_IC,
        ReasonCode.MEAN_IC_BELOW_BAR,
    ]
    keys = [r["idempotency_key"] for r in archive if r["subject_id"] == "wx_chal"]
    assert keys[0] == keys[1] != keys[2]
    assert [r["outcome"] for r in archive if r["subject_id"] == "wx_chal"] == [
        "INSUFFICIENT",
        "INSUFFICIENT",
        "FAIL",
    ]


def test_weather_keys_carry_bar_digest(tmp_path, archive):
    """MUST-FAIL-ON-OLD. Every other weather key ends ``|bar:<digest>`` — the base
    key unchanged in front of it — so a later bar version's verdict is a NEW row and
    not swallowed by ``ON CONFLICT (idempotency_key) DO NOTHING``."""
    t = _tour(tmp_path, [B] * 4, REAL_LOSS)
    t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    lost_key = _row(archive)["idempotency_key"]
    base_key = _row(archive, "weather_v2_baseline")["idempotency_key"]
    assert lost_key.startswith("auto_promote|weather|wx_chal|4|mean_ic_below_bar|bar:")
    assert base_key.startswith(f"auto_promote|weather|weather_v2_baseline|{BASELINE_REASON}|bar:")
    digest = _expected_digest(BAR)
    assert lost_key.endswith(f"|bar:{digest}") and base_key.endswith(f"|bar:{digest}")

    lost = AutoPromoteDecision("wx_chal", None, False, Reason(ReasonCode.MEAN_IC_BELOW_BAR))
    unscored = AutoPromoteDecision("wx_chal", None, False, Reason(ReasonCode.NO_MEAN_IC))
    entry = _chal(t.compute_leaderboard())
    spec = t.state.challengers["wx_chal"]
    v1 = [t._verdict_key(d, entry, spec, "auto_promote") for d in (lost, unscored)]
    t.PROMOTION_BAR = dataclasses.replace(BAR, version="weather-venue-bar-v2-test")
    v2 = [t._verdict_key(d, entry, spec, "auto_promote") for d in (lost, unscored)]
    assert v1[0] != v2[0] and v1[1] != v2[1]


def test_the_archived_bar_names_its_version(tmp_path, archive):
    """Real path: ``auto_promote_eligible`` → ``_record_verdicts`` → ``record_verdict``.
    The row says which registered bar judged it, and the thresholds in force."""
    t = _tour(tmp_path, [B] * 4, REAL_LOSS)
    t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    for name in ("wx_chal", "weather_v2_baseline"):
        bar = dict(_row(archive, name)["bar"])
        assert bar.pop("baseline_ic") == pytest.approx(B)
        assert bar == {
            "dsr_floor": 0.6,
            "streak_required": 3,
            "ic_delta_required": 0.02,
            "bar_version": "weather-venue-bar-v3",
            "bar_digest": _expected_digest(BAR),
            "streak_ic_delta": 0.02,
            "min_pred_std": 0.05,
            "fallback_baseline_ic": None,
            "edge_claim": BAR.edge_claim,
            "anchor": BAR.anchor,
            "paired_gate": BAR.paired_gate,
        }


def test_archived_thresholds_are_the_values_in_force(tmp_path):
    """The archive records what the instance APPLIED, not what was registered — a
    drifted instance is refused at the gate, and the row must not paper over it."""
    t = _tour(tmp_path, [B], [None])
    t.promotion_ic_delta = 0.003
    t.AUTO_PROMOTE_MIN_PRED_STD = 0.01
    t.baseline_ic = 0.80
    bar = t._verdict_bar()
    assert bar["streak_ic_delta"] == 0.003
    assert bar["min_pred_std"] == 0.01
    assert bar["fallback_baseline_ic"] == 0.80
    assert bar["bar_digest"] == _expected_digest(BAR)


# ── the bar itself ────────────────────────────────────────────────────────────────


def test_one_value_feeds_every_gate():
    """Literals, not a second reference to the bar: a moved field must fail here."""
    t = WeatherTournament()
    assert BAR.version == "weather-venue-bar-v3"
    assert BAR.ic_delta == 0.02
    assert t.promotion_ic_delta == 0.02
    assert WeatherTournament.AUTO_PROMOTE_IC_DELTA_REQUIRED == 0.02
    assert BAR.streak_required == 3
    assert t.promotion_streak_required == 3
    assert WeatherTournament.AUTO_PROMOTE_STREAK_REQUIRED == 3
    assert BAR.dsr_floor == 0.6
    assert WeatherTournament.AUTO_PROMOTE_DSR_FLOOR == 0.6
    assert BAR.min_pred_std == 0.05
    assert WeatherTournament.AUTO_PROMOTE_MIN_PRED_STD == 0.05
    assert BAR.fallback_baseline_ic is None
    assert t.baseline_ic is None
    assert WeatherTournament.PROMOTION_BAR is BAR


def test_bar_is_versioned_and_digest_covers_every_field():
    """The digest is the one computed here from the dataclass, and changing ANY field
    — text included — changes it."""
    assert BAR.digest() == _expected_digest(BAR)
    assert len(BAR.digest()) == 16 and int(BAR.digest(), 16) >= 0
    names = [f.name for f in dataclasses.fields(BAR)]
    assert names == [
        "version",
        "ic_delta",
        "streak_required",
        "dsr_floor",
        "min_pred_std",
        "fallback_baseline_ic",
        "basis",
        "edge_claim",
        "anchor",
        "paired_gate",
    ]
    for f in dataclasses.fields(BAR):
        v = getattr(BAR, f.name)
        if v is None:
            new: Any = 0.5
        elif isinstance(v, bool):
            new = not v
        elif isinstance(v, int | float):
            new = v + 1 if isinstance(v, int) else v + 1e-9
        else:
            new = v + "x"
        assert dataclasses.replace(BAR, **{f.name: new}).digest() != BAR.digest(), f.name
    with pytest.raises(dataclasses.FrozenInstanceError):
        BAR.ic_delta = 0.003


def test_the_bar_says_what_it_is_not():
    """The labels travel with every verdict; they must say what a reader would otherwise
    assume: not edge over the venue, not M4-countable while weather R2 fails (ADR-026),
    which paired gate judges (v2: none yet), and what the base gates do NOT guard
    (FOLD 10).

    Bar v3 is pinned BY NAME, not as "the current bar", and bar v4's claim by VALUE
    (ADR-026 Amendment 2026-10-19, §edge_claim): bar v4 must not become the current
    weather bar silently, and its claim names the comparator without saying "beats"."""
    from sibyl.research.weather_paired_gate import PAIRED_GATE_V1

    for bar in (BAR_V3, BAR_V2):
        assert bar.edge_claim.startswith("beats_incumbent_only")
        assert "not M4-countable" in bar.anchor and "ADR-026" in bar.anchor
        assert "#2318" in bar.anchor
    assert BAR is BAR_V3, "the bar in force is v3, by name"
    assert T.WEATHER_PROMOTION_BAR_V4.edge_claim == (
        "compared_against_venue_net_of_costs: selection-only bar, unconfirmed; two-sided legs, "
        "one position per event, 1 contract, whole-cent taker fee, latency unpriced; paper"
    )
    assert "beats" not in T.WEATHER_PROMOTION_BAR_V4.edge_claim
    assert BAR_V2.paired_gate.startswith("absent") and "PR-3b" in BAR_V2.paired_gate
    assert BAR_V3.paired_gate.startswith(f"paired-gate-v1:{PAIRED_GATE_V1.digest()}: ")
    assert "ONLY edge and multiplicity guard" in BAR_V3.paired_gate
    assert "dsr_floor NON-DISCRIMINATING" in BAR_V3.basis and "0.9534" in BAR_V3.basis
    assert "mean_ic gate unpaired, binds on matched rounds only" in BAR_V3.basis


def test_the_registered_bar_is_pinned_whole():
    """A registered bar is FORWARD-ONLY: a changed field is a new version, never an edit
    in place. Every other test derives its expected digest from BAR itself, so an
    in-place text edit — "not evidence of edge" -> "evidence of edge", "refused" ->
    "allowed" — kept every test green (the independent sweep's WB10-WB13 survived).
    Changing ANY value below means registering a new version, not editing this one.
    (This pins v1, which RSI PR-3a superseded and kept; v2 is pinned below.)"""
    assert dataclasses.asdict(BAR_V1) == {
        "version": "weather-venue-bar-v1",
        "ic_delta": 0.02,
        "streak_required": 4,
        "dsr_floor": 0.6,
        "min_pred_std": 0.05,
        "fallback_baseline_ic": None,
        "basis": (
            "ic = 1 - leg Brier vs venue verdict; bar = mean ic of the single venue-scored baseline"
        ),
        "edge_claim": "beats_incumbent_only: not evidence of edge over the venue",
        "anchor": (
            "not M4-countable: ADR-026 'The four preconditions (R1-R4)' voids it until "
            "weather R2 PASS; R2 is measured by docs/adr/026-r2-weather.sql (scorecard row: "
            "#2318)"
        ),
        "paired_gate": "absent: shadow promotion refused until RSI PR-3b",
    }


# ── weather-venue-bar-v2 (RSI PR-3a) ──────────────────────────────────────────────

#: The digests archived verdicts carry, each computed once from its registration (v1's
#: from 1c9bdcadc's WEATHER_PROMOTION_BAR). An archived key must keep resolving to its
#: bar, so neither may move.
V1_DIGEST = "fa1e94924bef48d7"
V2_DIGEST = "d21713fb6c196f80"


def test_bar_v2_is_pinned_whole():
    """v2's registration, whole. As for v1: changing any value below means registering
    a new version, not editing this one."""
    assert dataclasses.asdict(BAR_V2) == {
        "version": "weather-venue-bar-v2",
        "ic_delta": 0.02,
        "streak_required": 4,
        "dsr_floor": 0.6,
        "min_pred_std": 0.05,
        "fallback_baseline_ic": None,
        "basis": (
            "ic = 1 - event-weighted mean cell Brier vs venue verdict; n_observations = events; "
            "bar = mean ic of the single venue-scored baseline"
        ),
        "edge_claim": "beats_incumbent_only: not evidence of edge over the venue",
        "anchor": (
            "not M4-countable: ADR-026 'The four preconditions (R1-R4)' voids it until "
            "weather R2 PASS; R2 is measured by docs/adr/026-r2-weather.sql (scorecard row: "
            "#2318)"
        ),
        "paired_gate": "absent: shadow promotion refused until RSI PR-3b",
    }


def test_bar_v2_is_v1_with_the_event_basis():
    """Only the version and the basis moved; every threshold and label is v1's. v1's
    digest is still the one its archived verdicts carry, and v2's is its own."""
    names = [f.name for f in dataclasses.fields(BAR_V2)]
    assert {n for n in names if getattr(BAR_V1, n) != getattr(BAR_V2, n)} == {"version", "basis"}
    assert BAR_V1.digest() == V1_DIGEST
    assert BAR_V2.digest() == V2_DIGEST != V1_DIGEST


@pytest.mark.parametrize(
    ("cls", "version", "digest"),
    [(_V2Bar, "weather-venue-bar-v2", V2_DIGEST), (WeatherTournament, "weather-venue-bar-v3", "046a5e7c3cbda2db")],
    ids=["v2", "v3"],
)  # fmt: skip
def test_archived_verdicts_carry_their_bars_digest(tmp_path, archive, cls, version, digest):
    """Real path, ``auto_promote_eligible`` -> ``record_verdict``: the challenger's and the
    baseline's rows name the bar that judged them and end their idempotency key with its
    digest, so each version's verdict is a new row beside the others'."""
    t = _tour(tmp_path, [B] * 4, REAL_LOSS, cls=cls)
    t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    for name in ("wx_chal", "weather_v2_baseline"):
        row = _row(archive, name)
        assert row["bar"]["bar_version"] == version
        assert row["bar"]["bar_digest"] == digest
        assert row["idempotency_key"].endswith(f"|bar:{digest}")
        assert V1_DIGEST not in row["idempotency_key"]


# ── weather-venue-bar-v3 (RSI PR-3b) ──────────────────────────────────────────────

V3_DIGEST = "046a5e7c3cbda2db"


def test_bar_v3_is_v2_with_the_paired_gate_and_is_in_force():
    """v3 moves the version, the streak (3 PAIRED rounds), the basis (what the base gates
    do not guard) and the paired gate; every other threshold and label is v2's. v1's and
    v2's digests do not move, v3's is new, and v3 is the bar every weather gate reads."""
    names = [f.name for f in dataclasses.fields(BAR_V3)]
    assert {n for n in names if getattr(BAR_V2, n) != getattr(BAR_V3, n)} == {
        "version", "streak_required", "basis", "paired_gate",
    }  # fmt: skip
    assert BAR_V3.digest() == V3_DIGEST not in (V1_DIGEST, V2_DIGEST)
    assert T.WEATHER_PROMOTION_BAR is BAR_V3
    assert WeatherTournament.PROMOTION_BAR is BAR_V3
    assert WeatherTournament().PROMOTION_BAR is BAR_V3


def test_bar_v3_names_its_paired_gate_and_v2_names_none():
    from sibyl.research.weather_paired_gate import PAIRED_GATE_V1

    assert T.paired_gate_spec(BAR_V3) is PAIRED_GATE_V1
    assert T.paired_gate_spec(BAR_V2) is None and T.paired_gate_spec(BAR_V1) is None
    unknown = dataclasses.replace(BAR_V3, paired_gate="paired-gate-v1:0000000000000000: x")
    assert T.paired_gate_spec(unknown) is None, "a digest no spec has is no paired gate"
    renamed = dataclasses.replace(
        BAR_V3, paired_gate=f"paired-gate-v9:{PAIRED_GATE_V1.digest()}: x"
    )
    assert T.paired_gate_spec(renamed) is None, "the version must match too"


@pytest.mark.parametrize(
    "name", [f.name for f in dataclasses.fields(__import__("sibyl.research.weather_paired_gate", fromlist=["x"]).PairedGateSpec)]
)  # fmt: skip
def test_bar_v3s_digest_moves_with_every_paired_gate_field(name):
    """v3's identity covers the whole spec, through the digest in ``paired_gate``."""
    from sibyl.research.weather_paired_gate import PAIRED_GATE_V1

    old = getattr(PAIRED_GATE_V1, name)
    new = (
        (old + 1) if isinstance(old, int) else (old + 0.01) if isinstance(old, float) else old + "x"
    )
    assert new != old
    spec = dataclasses.replace(PAIRED_GATE_V1, **{name: new})
    moved = dataclasses.replace(
        BAR_V3, paired_gate=BAR_V3.paired_gate.replace(PAIRED_GATE_V1.digest(), spec.digest())
    )
    assert moved.digest() != BAR_V3.digest()


def test_bar_v3_is_pinned_whole():
    from sibyl.research.weather_paired_gate import PAIRED_GATE_V1

    assert dataclasses.asdict(BAR_V3) == {
        "version": "weather-venue-bar-v3",
        "ic_delta": 0.02,
        "streak_required": 3,
        "dsr_floor": 0.6,
        "min_pred_std": 0.05,
        "fallback_baseline_ic": None,
        "basis": (
            "ic = 1 - event-weighted mean cell Brier vs venue verdict; n_observations = events; "
            "bar = mean ic of the single venue-scored baseline; dsr_floor NON-DISCRIMINATING on "
            "the 1-Brier basis (measured 2026-09-25T20:31:08Z: the identity passes at 0.9534); "
            "mean_ic gate unpaired, binds on matched rounds only"
        ),
        "edge_claim": "beats_incumbent_only: not evidence of edge over the venue",
        "anchor": (
            "not M4-countable: ADR-026 'The four preconditions (R1-R4)' voids it until "
            "weather R2 PASS; R2 is measured by docs/adr/026-r2-weather.sql (scorecard row: "
            "#2318)"
        ),
        "paired_gate": (
            "paired-gate-v1:5df25b41a17be1b2: the paired, K-corrected lower bound (G2) is the "
            "ONLY edge and multiplicity guard; shadow promotion only"
        ),
    }
    assert PAIRED_GATE_V1.digest() == "5df25b41a17be1b2"


def test_the_baseline_row_is_archived_insufficient_not_fail(tmp_path, archive):
    """The baseline is the bar's reference, not a candidate: archived INSUFFICIENT under
    BASELINE_REASON. Returning FAIL would serve it to the synthesizer as "already tried
    and failed" (sweep survivor OF3: nothing asserted this row's outcome)."""
    t = _tour(tmp_path, [B] * 4, REAL_LOSS)
    t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    row = _row(archive, "weather_v2_baseline")
    assert row["outcome"] == "INSUFFICIENT"
    assert row["reason_code"] == BASELINE_REASON
    assert _row(archive)["outcome"] == "FAIL", "control: a real loss is still a FAIL"


def test_the_latch_refuses_a_pass_under_any_reason_code(tmp_path, monkeypatch):
    """The latch is keyed on the PASS itself, not on today's only pass code, so a future
    base-class pass path cannot slip past under a different label (sweep LA5 was
    equivalent today only because the base has one `return True`). (Under v2.)"""
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN, cls=_V2Bar)
    e = _chal(t.compute_leaderboard())
    other_pass = next(c for c in ReasonCode if c is not ReasonCode.STRICT_GATES_PASS)
    monkeypatch.setattr(
        Tournament, "is_auto_promotable", lambda self, entry, **kw: (True, Reason(other_pass))
    )
    ok, reason = t.is_auto_promotable(e)
    assert not ok and reason.code.value == "paired_gate_absent"


@pytest.mark.parametrize(
    "paired_gate",
    ["absent: a custom bar", "paired-gate-v1:0000000000000000: a digest no spec has"],
    ids=["absent", "unresolvable"],
)
def test_a_custom_bar_without_a_paired_gate_stays_latched(tmp_path, archive, paired_gate):
    """Round 1 (T10): the latch is keyed on the bar naming no RESOLVABLE paired gate, not
    on the bar being BAR_V2. A registered bar with v3's thresholds and no paired gate
    (or one that names a gate no spec has) refuses a clear winner PAIRED_GATE_ABSENT,
    archived INSUFFICIENT, and promotes nothing."""
    custom = dataclasses.replace(
        BAR_V3, version="weather-venue-bar-custom", paired_gate=paired_gate
    )
    assert T.paired_gate_spec(custom) is None, "precondition: no paired gate resolves"
    cls = type("_CustomBar", (WeatherTournament,), {"PROMOTION_BAR": custom})
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN, cls=cls)
    ok, _ = Tournament.is_auto_promotable(t, _chal(t.compute_leaderboard()))
    assert ok, "precondition: the probe clears the base gates"
    reg = _RegistrySpy()
    decs = t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object())
    assert reg.promoted == []
    d = next(d for d in decs if d.challenger_name == "wx_chal")
    assert d.reason.code == ReasonCode.PAIRED_GATE_ABSENT
    assert _row(archive)["outcome"] == "INSUFFICIENT"


def test_the_archived_digest_is_the_bar_that_judged(tmp_path, archive):
    """Under a PROMOTION_BAR override the archived ``bar_digest`` must be the override's —
    the same digest the idempotency key carries — not the module constant's (sweep VB12:
    equivalent today only because nothing overrides the bar)."""
    t = _tour(tmp_path, [B] * 4, REAL_LOSS)
    t.PROMOTION_BAR = dataclasses.replace(BAR, version="weather-venue-bar-v2-test")
    t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    row = _row(archive)
    assert row["bar"]["bar_digest"] == t.PROMOTION_BAR.digest() != BAR.digest()
    assert row["bar"]["bar_version"] == "weather-venue-bar-v2-test"
    assert row["idempotency_key"].endswith(f"|bar:{t.PROMOTION_BAR.digest()}")


# ── refusals: a different threshold is a new bar version, not an argument ────────


@pytest.mark.parametrize(
    "kwargs",
    [{"dsr_floor": 0.5}, {"streak_required": 4}, {"ic_delta_required": 0.003}],
    ids=["dsr_floor", "streak_required", "ic_delta_required"],
)
def test_off_bar_per_call_override_is_refused(tmp_path, archive, kwargs):
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    reg = _RegistrySpy()
    with pytest.raises(ValueError, match="pre-registered"):
        t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object(), **kwargs)
    assert reg.promoted == []
    assert archive == []


def test_off_bar_min_pred_std_is_refused(tmp_path):
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    with pytest.raises(ValueError, match="pre-registered"):
        t.is_auto_promotable(_chal(t.compute_leaderboard()), min_pred_std=0.01)


def test_on_bar_per_call_values_are_accepted(tmp_path):
    """``None`` and the registered values are not drift: the refusal compares, it
    does not fire on the mere presence of an argument."""
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    e = _chal(t.compute_leaderboard())
    _, reason = t.is_auto_promotable(
        e, dsr_floor=0.6, streak_required=3, ic_delta_required=0.02, min_pred_std=0.05
    )
    assert reason.code.value == "paired_missing"
    _, reason = t.is_auto_promotable(e)
    assert reason.code.value == "paired_missing"


@pytest.mark.parametrize(
    ("attr", "value"),
    [
        ("promotion_ic_delta", 0.003),
        ("promotion_streak_required", 4),
        ("baseline_ic", 0.80),
        ("AUTO_PROMOTE_IC_DELTA_REQUIRED", 0.003),
        ("AUTO_PROMOTE_STREAK_REQUIRED", 4),
        ("AUTO_PROMOTE_DSR_FLOOR", 0.5),
        ("AUTO_PROMOTE_MIN_PRED_STD", 0.01),
    ],
)
def test_instance_drift_is_refused(tmp_path, attr, value):
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    e = _chal(t.compute_leaderboard())
    setattr(t, attr, value)
    with pytest.raises(ValueError, match="pre-registered"):
        t.is_auto_promotable(e)


@pytest.mark.parametrize(
    "kwargs",
    [{"baseline_ic": 0.80}, {"promotion_ic_delta": 0.003}, {"promotion_streak_required": 3}],
    ids=["baseline_ic", "promotion_ic_delta", "promotion_streak_required"],
)
def test_constructor_override_is_refused(tmp_path, kwargs):
    with pytest.raises(TypeError):
        WeatherTournament(state_path=tmp_path / "s.json", **kwargs)


def test_a_base_class_constant_change_cannot_move_weather(monkeypatch):
    """Weather's strict thresholds come from the bar, not by inheritance."""
    monkeypatch.setattr(Tournament, "AUTO_PROMOTE_IC_DELTA_REQUIRED", 0.05)
    monkeypatch.setattr(Tournament, "AUTO_PROMOTE_STREAK_REQUIRED", 6)
    monkeypatch.setattr(Tournament, "AUTO_PROMOTE_DSR_FLOOR", 0.9)
    monkeypatch.setattr(Tournament, "AUTO_PROMOTE_MIN_PRED_STD", 0.2)
    assert WeatherTournament.AUTO_PROMOTE_IC_DELTA_REQUIRED == 0.02
    assert WeatherTournament.AUTO_PROMOTE_STREAK_REQUIRED == 3
    assert WeatherTournament.AUTO_PROMOTE_DSR_FLOOR == 0.6
    assert WeatherTournament.AUTO_PROMOTE_MIN_PRED_STD == 0.05


def test_n_active_reaches_the_posterior_floor(tmp_path, monkeypatch):
    """The override must forward ``n_active`` to the (dark-by-default) ADR-016 floor."""
    monkeypatch.setenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", "1")
    t = _tour(tmp_path, [B] * 4, CLEAR_WIN)
    seen: list[int | None] = []
    monkeypatch.setattr(t, "_posterior_floor", lambda e, bar, n: seen.append(n) or (True, 1.0, ""))
    t.is_auto_promotable(_chal(t.compute_leaderboard()), n_active=7)
    assert seen == [7]


# ── every other domain: byte-for-byte what it did (CONTROLS) ──────────────────────

#: (factory, domain, per-class promotion_ic_delta, baseline challenger name)
_OTHER_DOMAINS = [
    (lambda p: EquityTournament(state_path=p, baseline_ic=0.139), "equities", 0.01),
    (lambda p: CryptoTournament(state_path=p), "crypto", 0.005),
    (lambda p: NFLTournament(state_path=p), "nfl", 0.005),
    (lambda p: MLBTournament(state_path=p), "mlb", 0.005),
    (lambda p: NHLTournament(state_path=p), "nhl", 0.005),
    (lambda p: EconomicsTournament(state_path=p), "economics", 0.005),
    (lambda p: ST.StrategyTournament(state_path=p), "futures", ST.DEFAULT_PROMOTION_PSR_DELTA),
    (lambda p: ST.FuturesTournament(state_path=p), "futures", ST.DEFAULT_PROMOTION_PSR_DELTA),
    (lambda p: ST.CommodityTournament(state_path=p), "commodity", ST.DEFAULT_PROMOTION_PSR_DELTA),
    (lambda p: Tournament(domain="rstrat", state_path=p), "rstrat", 0.01),
]
_OTHER_IDS = [
    "equities",
    "crypto",
    "nfl",
    "mlb",
    "nhl",
    "economics",
    "strategy",
    "futures",
    "commodity",
    "bare-rstrat",
]


def _other(tmp_path, factory, base_ics, chal_ics):
    t = factory(tmp_path / "other.json")
    t._current_regime = lambda: None
    t.register_challenger(ChallengerSpec(name=f"{t.domain}_baseline", parent_model_id="p"))
    t.register_challenger(ChallengerSpec(name="wx_chal", parent_model_id="p"))
    for i, (b, c) in enumerate(zip(base_ics, chal_ics, strict=True)):
        at = (T0 + timedelta(days=7 * i)).isoformat()
        t.record_round(RoundResult(f"{t.domain}_baseline", at, b, 50, 50))
        t.record_round(RoundResult("wx_chal", at, c, 50 if c is not None else 0, 50))
    return t


@pytest.mark.parametrize(("factory", "domain", "delta"), _OTHER_DOMAINS, ids=_OTHER_IDS)
def test_other_domains_archive_exactly_what_they_did(tmp_path, archive, factory, domain, delta):
    """CONTROL. The base-class edit is the identity extraction of the ``bar`` literal:
    every other domain archives exactly the four-key dict, keys an unscored
    challenger per round count, and files it FAIL."""
    t = _other(tmp_path, factory, [0.5] * 4, [None] * 4)
    assert t.domain == domain
    assert t.promotion_ic_delta == delta
    assert (
        type(t).AUTO_PROMOTE_IC_DELTA_REQUIRED,
        type(t).AUTO_PROMOTE_STREAK_REQUIRED,
        type(t).AUTO_PROMOTE_DSR_FLOOR,
    ) == (0.02, 4, 0.6)
    assert getattr(type(t), "PROMOTION_BAR", None) is None
    t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    row = _row(archive)
    assert row["outcome"] == "FAIL"
    assert row["reason_code"].code == ReasonCode.NO_MEAN_IC
    assert row["idempotency_key"] == f"auto_promote|{domain}|wx_chal|4|no_mean_ic"
    bar = dict(row["bar"])
    assert bar.pop("baseline_ic") == pytest.approx(0.5)
    assert bar == {"dsr_floor": 0.6, "streak_required": 4, "ic_delta_required": 0.02}


@pytest.mark.parametrize(("factory", "domain", "delta"), _OTHER_DOMAINS, ids=_OTHER_IDS)
def test_other_domains_are_not_latched(tmp_path, archive, factory, domain, delta):
    """CONTROL. The latch is weather's: a clear winner elsewhere still clears the
    strict gates, is promoted, and is archived PASS."""
    t = _other(tmp_path, factory, [0.5] * 4, [0.60, 0.61, 0.59, 0.60])
    ok, reason = t.is_auto_promotable(_chal(t.compute_leaderboard()))
    assert ok and reason.code == ReasonCode.STRICT_GATES_PASS
    reg = _RegistrySpy()
    t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object())
    assert reg.promoted == [(t.model_id_for("wx_chal"), "shadow_production")]
    assert _row(archive)["outcome"] == "PASS"


def test_economics_keeps_its_own_incoherence(tmp_path, archive):
    """CONTROL. Probe A on economics is deliberately UNCHANGED (its 0.005 against the
    strict 0.02 needs its own pre-registered bar): streak 4, soft True, strict
    mean_ic_below_bar, archived FAIL."""
    t = _tour(tmp_path, [B] * 4, PROBE_A, cls=EconomicsTournament, base="economics_baseline")
    e = _chal(t.compute_leaderboard())
    assert e.consecutive_lead_rounds == 4
    assert e.eligible_for_shadow_soak is True
    ok, reason = t.is_auto_promotable(e)
    assert not ok and reason.code == ReasonCode.MEAN_IC_BELOW_BAR
    t.auto_promote_eligible(t.compute_leaderboard(), _RegistrySpy(), _verdict_db=object())
    assert _row(archive)["outcome"] == "FAIL"


def test_economics_and_equities_constructors_are_unchanged():
    """CONTROL. Signatures and defaults, read from the constructors themselves."""

    def defaults(cls: type) -> dict[str, Any]:
        return {n: p.default for n, p in inspect.signature(cls).parameters.items()}

    assert defaults(EconomicsTournament) == {
        "state_path": None,
        "baseline_ic": 0.65,
        "promotion_ic_delta": 0.005,
        "promotion_streak_required": 4,
        "max_active": MAX_ACTIVE_CHALLENGERS,
    }
    assert defaults(EquityTournament) == {
        "state_path": None,
        "baseline_ic": None,
        "promotion_ic_delta": 0.01,
        "promotion_streak_required": 4,
        "max_active": MAX_ACTIVE_CHALLENGERS,
        "bar_metadata_path": None,
    }


def _concrete_subclasses() -> set[type]:
    out: set[type] = set()
    stack = list(Tournament.__subclasses__())
    while stack:
        cls = stack.pop()
        if cls.__module__.startswith("sibyl."):
            out.add(cls)
        stack.extend(cls.__subclasses__())
    return out


@pytest.mark.parametrize(
    "name",
    [
        "is_auto_promotable",
        "_outcome_for",
        "_verdict_bar",
        "_verdict_key",
        "_is_promotion_eligible",
    ],
)
def test_override_inventory(name):
    """CONTROL. No class other than WeatherTournament overrides the five hooks PR-2
    touches — on 9fb96f1d6 none did, so this PR can only have added weather's."""
    assert {c.__name__ for c in _concrete_subclasses()} >= {
        "EquityTournament",
        "EconomicsTournament",
        "StrategyTournament",
        "FuturesTournament",
        "CommodityTournament",
        "WeatherTournament",
    }
    defining = {c for c in _concrete_subclasses() if name in c.__dict__}
    assert defining - {WeatherTournament} == set()


#: ReasonCode on 9fb96f1d6, verbatim. Values are archive keys: none may move.
_PRE_PR_REASON_CODES = {
    "NO_MEAN_IC": "no_mean_ic",
    "NO_BASELINE_BAR": "no_baseline_bar",
    "MEAN_IC_BELOW_BAR": "mean_ic_below_bar",
    "STREAK_BELOW_REQUIRED": "streak_below_required",
    "DSR_BELOW_FLOOR": "dsr_below_floor",
    "DSR_UNCOMPUTABLE": "dsr_uncomputable",
    "PRED_STD_DEGENERATE": "pred_std_degenerate",
    "POSTERIOR_FLOOR": "posterior_floor",
    "LOST_TO_BASELINE": "lost_to_baseline",
    "BASELINE_NOT_A_CANDIDATE": "baseline_not_a_candidate",
    "INCUMBENT_SELF_PROMOTION": "incumbent_self_promotion",
    "ALREADY_SHADOW": "already_shadow",
    "STRICT_GATES_PASS": "strict_gates_pass",
    "BACKTEST_GATE_HOLD": "backtest_gate_hold",
    "BACKTEST_GATE_PASS": "backtest_gate_pass",
    "BACKTEST_GATE_ERROR": "backtest_gate_error",
    "BACKTEST_GATE_SKIPPED": "backtest_gate_skipped",
    "ADR005_HOLD": "adr005_hold",
    "ADR005_EVAL_ERROR": "adr005_eval_error",
    "SPEC_ERROR": "spec_error",
    "REGISTER_ERROR": "register_error",
    "REGISTRY_PROMOTE_FAILED": "registry_promote_failed",
    "ARTIFACT_REGISTERED": "artifact_registered",
    "ARTIFACT_ALREADY_REGISTERED": "artifact_already_registered",
}


def test_reasoncode_existing_values_frozen():
    """CONTROL. PR-2, PR-3b, S3-pre and S3a-1 add codes; they move none."""
    assert {n: ReasonCode[n].value for n in _PRE_PR_REASON_CODES} == _PRE_PR_REASON_CODES
    assert {c.name for c in ReasonCode} - set(_PRE_PR_REASON_CODES) <= {
        "PAIRED_GATE_ABSENT", *_PR3B_REASON_CODES, *_S3PRE_REASON_CODES, *_S3A1_REASON_CODES,
    }  # fmt: skip


#: RSI PR-3b's codes: the paired gate module's code strings, and NOT_SELECTED (D3).
_PR3B_REASON_CODES = {
    "PAIRED_MISSING", "PAIRED_STREAK_INCOMPLETE", "ROUND_TOO_SMALL", "PAIRED_LB_BELOW_DELTA", "FAMILY_COUNT_UNREADABLE",
    "EVIDENCE_FLOOR_UNMET", "EVENT_RECORDS_DISAGREE", "CLIMATOLOGY_FLOOR", "R2_NOT_PASS",
    "R2_UNMEASURED", "NOT_SELECTED", "PAIRED_GATE_PASS",
}  # fmt: skip

#: RSI S3-pre's codes: a passer withheld from shadow before the ranking.
_S3PRE_REASON_CODES = {"SHADOW_OCCUPIED", "REGISTRY_UNREADABLE", "NOT_EXPERIMENTAL"}

#: RSI S3a-1 (b)'s codes: the weather flip, conditional and atomic with its pre-registration.
_S3A1_REASON_CODES = {"TRANSITION_REFUSED", "PREREGISTRATION_FAILED", "REGISTRY_WRITE_FAILED"}


def test_every_paired_gate_code_is_a_reason_code():
    """The pure module returns strings; the tournament maps each to its ReasonCode, and
    so to the archive. A code with no member would raise at the gate."""
    from sibyl.research import weather_paired_gate as G

    codes = {
        v for k, v in vars(G).items() if k.isupper() and isinstance(v, str) and k != "ZERO_SE_TOL"
    }
    assert codes <= {c.value for c in ReasonCode}
    assert {c.lower() for c in _PR3B_REASON_CODES} - {"not_selected"} <= codes
    assert {ReasonCode(c) for c in G.INSUFFICIENT_CODES} <= WeatherTournament._INSUFFICIENT_CODES
