"""Crypto live-gate trial pre-registration at the tournament shadow flip (ADR-021).

Crypto challengers earn ``shadow_production`` via ``auto_promote_eligible`` (not the
retrain loop), so the live-gate trial must be FROZEN there — incumbent =
``spec.parent_model_id`` or ``crypto_v16b`` + its registry version — or the live
confirmation stays NO_PRE_REGISTRATION forever. These tests pin: the trial row is
written at the flip, a registration failure NEVER blocks the flip, and non-crypto
domains are untouched.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.research.tournament import (
    ChallengerSpec,
    CryptoTournament,
    EquityTournament,
    LeaderboardEntry,
)


def _entry(name: str, *, mean_ic: float = 0.80) -> LeaderboardEntry:
    """Clears the crypto strict gates (baseline 0.75 + 0.02 delta, DSR/streak)."""
    return LeaderboardEntry(
        challenger_name=name,
        n_rounds=4,
        mean_ic=mean_ic,
        std_ic=0.05,
        ic_ir=2.0,
        deflated_sharpe=0.7,
        last_ic=mean_ic,
        consecutive_lead_rounds=4,
        eligible_for_shadow_soak=True,
        last_updated="2026-06-28T12:00:00+00:00",
        pred_std=0.23,
    )


class FakeRegistry:
    """Duck-typed registry: get() resolves entries, promote() records the flip."""

    def __init__(self, entries: dict[str, Any]) -> None:
        self.entries = entries
        self.promoted: list[tuple[str, str]] = []

    def get(self, model_id: str) -> Any:
        return self.entries.get(model_id)

    def promote(self, model_id: str, to_status: str) -> None:
        self.promoted.append((model_id, to_status))


class FakePreregDb:
    """Captures the promotion_trial_registry INSERT (ON CONFLICT DO NOTHING RETURNING
    trial_id). Row i's trial_id is 100 + i: offset, so no trial id equals a registry
    version by coincidence (round 4: with id 1 == version 1 a swapped stamp survived). A
    second insert of the same natural key returns no row, as ON CONFLICT DO NOTHING does."""

    FIRST_ID = 100

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.rows: list[tuple[Any, ...]] = []

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> tuple[Any, ...] | None:
        if self.fail:
            raise RuntimeError("PG down")
        assert params is not None
        if any(r[:4] == params[:4] for r in self.rows):
            return None  # ON CONFLICT DO NOTHING: the first frozen trial stands
        self.rows.append(params)
        return (self.FIRST_ID + len(self.rows) - 1,)


class _KeyTaken(FakePreregDb):
    """Every natural key already frozen by an earlier flip: the INSERT returns no row."""

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> tuple[Any, ...] | None:
        assert params is not None
        self.rows.append(params)
        return None


@pytest.fixture
def crypto_tournament(tmp_path):  # noqa: ANN001, ANN201
    t = CryptoTournament(state_path=tmp_path / "tournament.json")
    t.register_challenger(ChallengerSpec(name="crypto_tft_v17", parent_model_id="crypto_v16b"))
    return t


def _registry() -> FakeRegistry:
    return FakeRegistry(
        {
            "crypto_tft_v17": SimpleNamespace(
                model_id="crypto_tft_v17", version=3, status="experimental"
            ),
            "crypto_v16b": SimpleNamespace(model_id="crypto_v16b", version=16, status="production"),
        }
    )


def test_crypto_shadow_flip_pre_registers_live_trial(crypto_tournament) -> None:  # noqa: ANN001
    registry = _registry()
    db = FakePreregDb()

    decisions = crypto_tournament.auto_promote_eligible(
        [_entry("crypto_tft_v17")], registry, _prereg_db=db
    )

    assert decisions[0].promoted is True
    assert ("crypto_tft_v17", "shadow_production") in [(m, s) for m, s in registry.promoted]
    assert len(db.rows) == 1
    params = db.rows[0]
    # (model_id, version, domain, metric_kind, ..., incumbent_id, incumbent_version)
    assert params[0] == "crypto_tft_v17"
    assert params[1] == 3  # the challenger's registry version
    assert params[2] == "crypto"
    assert params[3] == "rps"  # the live-gate quantity (Task 2), frozen into the trial
    assert params[9] == "crypto_v16b"  # FROZEN incumbent = spec.parent_model_id
    assert params[10] == 16  # ... at its registry version


def test_prereg_failure_never_blocks_the_flip(crypto_tournament) -> None:  # noqa: ANN001
    registry = _registry()
    db = FakePreregDb(fail=True)

    decisions = crypto_tournament.auto_promote_eligible(
        [_entry("crypto_tft_v17")], registry, _prereg_db=db
    )

    # The prereg INSERT raised, but the shadow flip already happened and stands.
    assert decisions[0].promoted is True
    assert ("crypto_tft_v17", "shadow_production") in registry.promoted


def test_incumbent_falls_back_to_crypto_v16b_when_spec_has_no_parent(tmp_path) -> None:  # noqa: ANN001
    t = CryptoTournament(state_path=tmp_path / "tournament.json")
    t.register_challenger(ChallengerSpec(name="crypto_mamba_v17", parent_model_id=""))
    registry = FakeRegistry(
        {
            "crypto_mamba_v17": SimpleNamespace(
                model_id="crypto_mamba_v17", version=1, status="experimental"
            ),
            "crypto_v16b": SimpleNamespace(model_id="crypto_v16b", version=16, status="production"),
        }
    )
    db = FakePreregDb()

    decisions = t.auto_promote_eligible([_entry("crypto_mamba_v17")], registry, _prereg_db=db)

    assert decisions[0].promoted is True
    assert len(db.rows) == 1
    assert db.rows[0][9] == "crypto_v16b"
    assert db.rows[0][10] == 16


def test_non_crypto_domain_never_pre_registers_here(tmp_path) -> None:  # noqa: ANN001
    # Equities pre-registers in retrain_loop._pre_register_shadow_trial, not here.
    t = EquityTournament(state_path=tmp_path / "tournament.json", baseline_ic=0.139)
    t.register_challenger(ChallengerSpec(name="eq_variant", parent_model_id="equities_v7"))
    registry = FakeRegistry(
        {"eq_variant": SimpleNamespace(model_id="eq_variant", version=1, status="experimental")}
    )
    db = FakePreregDb()

    decisions = t.auto_promote_eligible(
        [_entry("eq_variant", mean_ic=0.18)], registry, _prereg_db=db
    )

    assert decisions[0].promoted is True
    assert db.rows == []  # no trial written from the equities tournament path


# ── RSI S2': the weather flip pre-registers too ─────────────────────────────────────


def _weather_registry() -> FakeRegistry:
    return FakeRegistry(
        {
            "weather_blend_x": SimpleNamespace(
                model_id="weather_blend_x", version=1, status="shadow_production"
            ),
            "weather_v2": SimpleNamespace(model_id="weather_v2", version=2, status="production"),
        }
    )


def test_the_weather_flip_pre_registers_its_live_trial(tmp_path) -> None:  # noqa: ANN001
    """Before RSI S2' the weather flip returned before writing anything, so a weather
    shadow read NO_PRE_REGISTRATION forever. The trial freezes the weather bar from
    configs/autopilot.toml ([domains.weather]: 60 / 60 / 0.02 / 0.02 / 0.5), the weather
    metric, and weather_v2 at its registry version."""
    from sibyl.research.tournament import WeatherTournament

    t = WeatherTournament(state_path=tmp_path / "tournament.json")
    db = FakePreregDb()
    t._pre_register_live_trial(
        "weather_blend_x", {"parent_model_id": "weather_v2"}, _weather_registry(), _db=db
    )
    assert db.rows == [
        (
            "weather_blend_x",
            1,
            "weather",
            "weather_event_brier_look1",
            60,
            60,
            0.02,
            0.02,
            0.5,
            "weather_v2",
            2,
        )
    ]


def test_the_weather_fallback_incumbent_is_the_familys_parent(tmp_path) -> None:  # noqa: ANN001
    from sibyl.research import tournament as tm
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import WeatherTournament

    assert tm._LIVE_TRIAL_FALLBACK_INCUMBENT["weather"] == wp.PARENT_MODEL_ID
    t = WeatherTournament(state_path=tmp_path / "tournament.json")
    db = FakePreregDb()
    t._pre_register_live_trial("weather_blend_x", {}, _weather_registry(), _db=db)
    assert db.rows[0][9] == "weather_v2" and db.rows[0][10] == 2


class _OnConflictDb:
    """``promotion_trial_registry`` with its UNIQUE key: INSERT ... ON CONFLICT DO NOTHING
    returns no row for a repeat, and the SELECT reads the stored (first) row back."""

    def __init__(self) -> None:
        self.stored: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        self.inserts = 0

    def execute_returning(self, query: str, params: tuple[Any, ...] | None = None):  # noqa: ANN201
        assert params is not None
        self.inserts += 1
        key = (params[0], params[1], params[2], params[3])
        if key in self.stored:
            return None
        self.stored[key] = params
        return (len(self.stored),)

    def fetch_one_dict(self, query: str, params: tuple[Any, ...] | None = None):  # noqa: ANN201
        domain, model_id, version = params  # type: ignore[misc]
        for (m, v, d, _mk), p in self.stored.items():
            if (m, v, d) == (model_id, version, domain):
                cols = (
                    "model_id model_version domain metric_kind min_n superiority_n "
                    "epsilon_degradation margin max_mismatch_frac incumbent_id incumbent_version"
                ).split()
                return {
                    **dict(zip(cols, p, strict=True)),
                    "registered_at": "2026-10-01T00:00:00+00:00",
                }
        return None


def test_a_repeated_weather_flip_keeps_the_first_frozen_bar(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """Exactly one trial per flipped θ, and a config edit between two flips does not
    move its bar: the live gate reads the FIRST registration."""
    from sibyl.autopilot import live_confirmation as lc
    from sibyl.autopilot import retrain_loop as rl
    from sibyl.research.tournament import WeatherTournament

    t = WeatherTournament(state_path=tmp_path / "tournament.json")
    db = _OnConflictDb()
    t._pre_register_live_trial(
        "weather_blend_x", {"parent_model_id": "weather_v2"}, _weather_registry(), _db=db
    )

    real_load = rl.AutopilotConfig.load

    def _edited(path):  # noqa: ANN001, ANN202
        cfg = real_load(path)
        cfg.domains["weather"].live_min_n = 999
        cfg.domains["weather"].live_margin = 0.5
        return cfg

    monkeypatch.setattr(rl.AutopilotConfig, "load", staticmethod(_edited))
    t._pre_register_live_trial(
        "weather_blend_x", {"parent_model_id": "weather_v2"}, _weather_registry(), _db=db
    )

    assert db.inserts == 2 and len(db.stored) == 1
    prereg = lc.read_pre_registration(
        db, domain="weather", model_id="weather_blend_x", model_version=1
    )
    assert prereg is not None
    assert (prereg.min_n, prereg.superiority_n, prereg.margin) == (60, 60, 0.02)
    assert prereg.metric_kind == "weather_event_brier_look1" and prereg.incumbent_id == "weather_v2"


def test_the_family_flip_pre_registers_only_the_theta_it_promotes(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """Through the real weather path: two θ clear PR-3b's paired gate, the run promotes
    one (D3) and freezes exactly that θ's trial, with the weather bar and the family's
    parent as the incumbent. The unselected passer gets no trial."""
    from .test_weather_paired_gate import _good25, _v3_tour

    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25(shift=0.03)}
    _wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    hi, lo = specs[(0.25, 0.25)], specs[(0.5, 0.5)]
    db = FakePreregDb()
    decisions = {
        d.challenger_name: d
        for d in t.auto_promote_eligible(
            t.compute_leaderboard(), reg, _verdict_db=object(), _prereg_db=db
        )
    }
    assert decisions[hi.name].promoted is True and decisions[lo.name].promoted is False
    assert reg.get("weather_v2") is None  # this world never registers the parent...
    assert db.rows == [
        (
            hi.name,
            int(reg.get(hi.name).version),
            "weather",
            "weather_event_brier_look1",
            60,
            60,
            0.02,
            0.02,
            0.5,
            "weather_v2",
            1,  # ...so its frozen version is the documented fallback
        )
    ]


# ── PR-B round 2 (tau, option A): the promotion verdict carries the frozen version ────


def test_the_weather_promotion_verdict_carries_the_version_its_trial_froze(
    tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    """The scorecard's M4 joins a promotion to ITS trial on (model_id, version); before
    this, the verdict recorded no version and the reader took the model's NEWEST trial.
    The version is read ONCE at the flip and carried by both writes. It enters neither the
    verdict's idempotency key nor its bar."""
    import sibyl.research.verdicts as V

    from .test_weather_paired_gate import _good25, _v3_tour

    written: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: written.append(kw) or 1)
    _, t, reg, _ = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    db = FakePreregDb()
    decisions = t.auto_promote_eligible(
        t.compute_leaderboard(), reg, _verdict_db=object(), _prereg_db=db
    )
    (promoted,) = [d for d in decisions if d.promoted]
    (trial,) = db.rows
    (verdict,) = [w for w in written if w["stage"] == "auto_promote" and w["outcome"] == "PASS"]
    frozen = trial[1]
    assert verdict["reason_detail"]["model_version"] == frozen == reg.get(promoted.model_id).version
    # Round 3: and the id of THE trial this flip created (the fake's row 0 is id 100),
    # never the version (round 4, Kimi: 1 == 1 let a swapped stamp survive).
    assert verdict["reason_detail"]["trial_id"] == promoted.trial_id == FakePreregDb.FIRST_ID
    assert promoted.trial_id != promoted.model_version
    # Neither stamp enters the key or the bar: built with and without them, they are equal.
    board = {e.challenger_name: e for e in t.compute_leaderboard()}
    entry, spec = board[promoted.challenger_name], t.state.challengers[promoted.challenger_name]
    bare = replace(promoted, model_version=None, trial_id=None)
    stamped_key = t._verdict_key(promoted, entry, spec, "auto_promote")
    assert stamped_key == t._verdict_key(bare, entry, spec, "auto_promote")
    assert verdict["idempotency_key"] == stamped_key
    assert verdict["bar"] == t._verdict_bar()


@pytest.mark.parametrize("failure", ["insert", "conflict"])
def test_a_flip_that_froze_no_trial_records_no_trial_id(tmp_path, monkeypatch, failure) -> None:  # noqa: ANN001
    """The flip froze no trial of its own, so the verdict claims none: it records no
    trial_id (the version it read stays). ``insert``: the fail-soft pre-registration
    FAILED (round 3's repro). ``conflict`` (round 4, OpenAI/DeepSeek/GLM): an EARLIER flip
    already froze this (model, version), the INSERT returns no row, and that earlier trial
    is never stamped on this promotion."""
    import sibyl.research.verdicts as V

    from .test_weather_paired_gate import _good25, _v3_tour

    written: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: written.append(kw) or 1)
    _, t, reg, _ = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    db = FakePreregDb(fail=failure == "insert")
    if failure == "conflict":
        # An earlier flip already froze this (model, version): to the writer, the INSERT
        # simply returns no row (ON CONFLICT DO NOTHING RETURNING).
        db = _KeyTaken()
    decisions = t.auto_promote_eligible(
        t.compute_leaderboard(), reg, _verdict_db=object(), _prereg_db=db
    )
    (promoted,) = [d for d in decisions if d.promoted]
    (verdict,) = [w for w in written if w["stage"] == "auto_promote" and w["outcome"] == "PASS"]
    assert promoted.trial_id is None
    assert "trial_id" not in verdict["reason_detail"]
    assert verdict["reason_detail"]["model_version"] == reg.get(promoted.model_id).version


def test_the_stamp_is_the_version_the_loop_read_not_a_later_read(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """The version the flip carries is the one the promotion loop READ (``current``, the
    row its status guard checked), never a second read after ``promote``. RSI S3a-1 binds
    the weather flip to that same read and freezes the trial at it inside the flip's
    transaction, so the verdict must carry that read too. Here a re-register lands between
    the read and the stamp: the moved version must reach neither write. Red on a
    post-promote re-read, which carries the moved version into both."""
    from dataclasses import replace

    import sibyl.research.verdicts as V

    from .test_weather_paired_gate import _good25, _v3_tour

    written: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: written.append(kw) or 1)
    _, t, reg, _ = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    read: dict[str, int] = {}
    # The flip's write: ``promote`` today; a conditional ``transition`` where the registry
    # has one. Hooked by name so this pin still fires if the flip changes method.
    flip = "transition" if hasattr(reg, "transition") else "promote"
    real_flip = getattr(reg, flip)

    def flip_then_reregister(model_id: str, *args: Any, **kwargs: Any) -> Any:
        read[model_id] = reg.get(model_id).version
        out = real_flip(model_id, *args, **kwargs)
        # The re-register: a NEW row, as a PG re-read returns (the JSON backend's get
        # hands out its stored object, so an in-place edit would move the loop's read).
        reg._entries[model_id] = replace(reg.get(model_id), version=read[model_id] + 1)
        return out

    monkeypatch.setattr(reg, flip, flip_then_reregister)
    db = FakePreregDb()
    decisions = t.auto_promote_eligible(
        t.compute_leaderboard(), reg, _verdict_db=object(), _prereg_db=db
    )
    (promoted,) = [d for d in decisions if d.promoted]
    (trial,) = db.rows
    (verdict,) = [w for w in written if w["stage"] == "auto_promote" and w["outcome"] == "PASS"]
    loop_read = read[promoted.model_id]
    assert reg.get(promoted.model_id).version == loop_read + 1  # it did move
    assert verdict["reason_detail"]["model_version"] == trial[1] == loop_read


def test_an_unreadable_version_pre_registers_nothing_and_says_why(
    crypto_tournament, caplog
) -> None:  # noqa: ANN001
    """The flip hands ``None`` when the registry version could not be read: no trial is
    frozen at a guessed version, and the warning names the reason (not the generic
    "failed to pre-register" a TypeError deeper down would log)."""
    db = FakePreregDb()
    with caplog.at_level("WARNING"):
        crypto_tournament._pre_register_live_trial(
            "crypto_tft_v17", {}, _registry(), _db=db, challenger_version=None
        )
    assert db.rows == []
    assert "registry version is unreadable" in caplog.text
    assert "failed to pre-register" not in caplog.text
