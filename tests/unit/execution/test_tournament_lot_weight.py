"""Thompson lot-weighting consumer (LiveTrader ← trading/tournament_bandit).

The nightly ranker Thompson-weights the variant leaderboard into
``data/tournament/allocation_weights.json``; ``LiveTrader`` scales a tournament
variant's ENTRY quantities by ``lot_multiplier_for(variant)`` BEFORE the risk
check. These tests pin the safety envelope:

* paper-only — a live/production-mode book NEVER scales, even misconfigured
  with a variant name (the bandit read must not even be attempted);
* exits are never scaled (opposite-side-vs-held-position exemption);
* floors at 1 contract (the bandit's exploration floor);
* degrades to 1.0 on kill env / missing file / any read error.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from sibyl.execution.live_trader import LiveTrader
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal


class _FakeTrader:
    """Minimal host for the bound methods — no LiveTrader construction."""

    _LOT_WEIGHT_TTL_S = LiveTrader._LOT_WEIGHT_TTL_S
    _tournament_lot_multiplier = LiveTrader._tournament_lot_multiplier
    _apply_tournament_lot_weight = LiveTrader._apply_tournament_lot_weight
    _publish_tournament_rec = LiveTrader._publish_tournament_rec

    def __init__(self, variant: str = "crypto_aggressive", mode: str = "paper") -> None:
        self._config = SimpleNamespace(tournament_variant=variant, mode=mode)


def _signal(qty: int = 10, side: Side = Side.YES) -> Signal:
    return Signal(
        contract_id="TEST-01",
        side=side,
        quantity=qty,
        price_cents=55,
        edge_cents=5,
        model_prob=0.60,
        confidence=0.8,
        strategy="test",
    )


def _held(contract_id: str = "TEST-01", side: Side = Side.NO, qty: int = 5):
    return SimpleNamespace(contract_id=contract_id, side=side, quantity=qty)


# ── _tournament_lot_multiplier ──────────────────────────────────────────


def test_multiplier_reads_bandit_for_paper_variant(monkeypatch):
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    t = _FakeTrader(variant="crypto_aggressive", mode="paper")
    assert t._tournament_lot_multiplier() == 2.0


def test_multiplier_never_reads_bandit_outside_paper(monkeypatch):
    """SAFETY: a live-mode book must not even ATTEMPT the bandit read."""

    def _boom(name, **kw):  # pragma: no cover - must not be called
        raise AssertionError("bandit read attempted on a non-paper book")

    monkeypatch.setattr("sibyl.trading.tournament_bandit.lot_multiplier_for", _boom)
    for mode in ("live", "production"):
        t = _FakeTrader(variant="crypto_aggressive", mode=mode)
        assert t._tournament_lot_multiplier() == 1.0


def test_multiplier_one_without_variant(monkeypatch):
    def _boom(name, **kw):  # pragma: no cover - must not be called
        raise AssertionError("bandit read attempted without a variant")

    monkeypatch.setattr("sibyl.trading.tournament_bandit.lot_multiplier_for", _boom)
    t = _FakeTrader(variant="", mode="paper")
    assert t._tournament_lot_multiplier() == 1.0


def test_multiplier_kill_env(monkeypatch):
    monkeypatch.setenv("SIBYL_TOURNAMENT_LOT_WEIGHTS_DISABLE", "1")
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    t = _FakeTrader()
    assert t._tournament_lot_multiplier() == 1.0


def test_multiplier_fail_soft_on_read_error(monkeypatch):
    def _boom(name, **kw):
        raise OSError("disk gone")

    monkeypatch.setattr("sibyl.trading.tournament_bandit.lot_multiplier_for", _boom)
    t = _FakeTrader()
    assert t._tournament_lot_multiplier() == 1.0


def test_multiplier_failure_is_not_cached(monkeypatch):
    """A transient read error must not mute the weights for a full TTL."""

    def _boom(name, **kw):
        raise OSError("transient")

    monkeypatch.setattr("sibyl.trading.tournament_bandit.lot_multiplier_for", _boom)
    t = _FakeTrader()
    assert t._tournament_lot_multiplier() == 1.0
    # Recovery: the very next call re-reads and gets the real multiplier.
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    assert t._tournament_lot_multiplier() == 2.0


def test_multiplier_ttl_caches_the_read(monkeypatch):
    calls = {"n": 0}

    def _counting(name, **kw):
        calls["n"] += 1
        return 1.7

    monkeypatch.setattr("sibyl.trading.tournament_bandit.lot_multiplier_for", _counting)
    t = _FakeTrader()
    assert t._tournament_lot_multiplier() == 1.7
    assert t._tournament_lot_multiplier() == 1.7
    assert calls["n"] == 1  # second call served from the TTL cache


def test_multiplier_end_to_end_real_weights_file(monkeypatch, tmp_path):
    """No mocks: ranker-written file → lot_multiplier_for → trader multiplier.

    weight 0.6 of 3 variants → 0.6 * 3 = 1.8 (within [0.25, 2.5] clamps).
    """
    from sibyl.trading.tournament_bandit import DEFAULT_ALLOCATION_PATH, write_allocation_weights

    monkeypatch.chdir(tmp_path)  # DEFAULT_ALLOCATION_PATH is repo-relative
    write_allocation_weights(
        {"crypto_aggressive": 0.6, "crypto_baseline": 0.25, "crypto_conservative": 0.15},
        path=Path(DEFAULT_ALLOCATION_PATH),
    )
    t = _FakeTrader(variant="crypto_aggressive", mode="paper")
    assert abs(t._tournament_lot_multiplier() - 1.8) < 1e-9


# ── _apply_tournament_lot_weight ────────────────────────────────────────


def test_apply_scales_entry_and_stamps_metadata(monkeypatch):
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    t = _FakeTrader()
    sig = _signal(qty=4)
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 8
    assert sig.metadata["tournament_lot_mult"] == 2.0
    assert sig.metadata["pre_lot_weight_quantity"] == 4


def test_apply_floors_at_one_contract(monkeypatch):
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 0.25
    )
    t = _FakeTrader()
    sig = _signal(qty=1)
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 1  # never zeroed — the exploration floor
    # Attribution survives the floor: mult recorded even though qty unchanged.
    assert sig.metadata["tournament_lot_mult"] == 0.25
    assert sig.metadata["pre_lot_weight_quantity"] == 1


def test_apply_stamps_even_when_rounding_noops(monkeypatch):
    """mult != 1.0 but rounding lands on the same qty → stamped, unmutated.

    Attribution can distinguish "mult was 1.0" from "mult applied but
    rounding ate it" (panel consensus fix).
    """
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 1.04
    )
    t = _FakeTrader()
    sig = _signal(qty=10)  # round(10.4) == 10
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 10
    assert sig.metadata["tournament_lot_mult"] == 1.04


def test_apply_is_idempotent(monkeypatch):
    """A signal is scaled at most once — re-application never compounds."""
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    t = _FakeTrader()
    sig = _signal(qty=4)
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 8
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 8  # not 16
    assert sig.metadata["pre_lot_weight_quantity"] == 4  # original preserved


def test_apply_never_scales_sideless_signal(monkeypatch):
    """A side-less (malformed) signal is unclassifiable — never scaled."""
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    t = _FakeTrader()
    sig = _signal(qty=4)
    sig.side = None  # type: ignore[assignment]
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 4
    assert not (sig.metadata or {})


def test_apply_shrinks_laggard(monkeypatch):
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 0.25
    )
    t = _FakeTrader()
    sig = _signal(qty=8)
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 2


def test_apply_never_scales_an_exit(monkeypatch):
    """Opposite-side signal vs a held position must close the REAL position."""
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    t = _FakeTrader()
    sig = _signal(qty=5, side=Side.YES)
    held_no = _held(side=Side.NO)  # opposite side, same contract → exit
    t._apply_tournament_lot_weight(sig, positions=[held_no])
    assert sig.quantity == 5
    assert not (sig.metadata or {})


def test_apply_scales_same_side_addon(monkeypatch):
    """Same-side signal vs a held position is an ADD-ON entry — scaled."""
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    t = _FakeTrader()
    sig = _signal(qty=5, side=Side.YES)
    held_yes = _held(side=Side.YES)
    t._apply_tournament_lot_weight(sig, positions=[held_yes])
    assert sig.quantity == 10


def test_apply_skips_zero_or_negative_quantity(monkeypatch):
    def _boom(name, **kw):  # pragma: no cover - must not be called
        raise AssertionError("multiplier consulted for a qty<=0 signal")

    monkeypatch.setattr("sibyl.trading.tournament_bandit.lot_multiplier_for", _boom)
    t = _FakeTrader()
    sig = _signal(qty=0)
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 0


def test_apply_noop_for_non_variant_book(monkeypatch):
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    t = _FakeTrader(variant="", mode="paper")
    sig = _signal(qty=4)
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 4


# ── publisher stamps the effective multiplier onto the rec (task #104) ──


def test_publisher_stamps_effective_lot_mult(monkeypatch):
    """The rec carries scaled/original (rounding-true) so the ranker can
    recover unit-size PnL. Scale 4 → 8 (mult 2.0), publish, assert stamp."""
    monkeypatch.setattr(
        "sibyl.trading.tournament_bandit.lot_multiplier_for", lambda name, **kw: 2.0
    )
    captured = {}
    monkeypatch.setattr(
        "sibyl.monitoring.recommendations.publish_recommendation",
        lambda rec: captured.update(rec=rec),
    )
    t = _FakeTrader()
    sig = _signal(qty=4)
    t._apply_tournament_lot_weight(sig, positions=[])
    assert sig.quantity == 8
    rec_id = t._publish_tournament_rec(sig)
    assert rec_id
    assert captured["rec"].lot_mult == 2.0  # 8 / 4, rounding-true
    assert captured["rec"].qty == 8.0


def test_publisher_defaults_mult_one_for_unscaled_signal(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "sibyl.monitoring.recommendations.publish_recommendation",
        lambda rec: captured.update(rec=rec),
    )
    t = _FakeTrader()
    sig = _signal(qty=4)  # never scaled — no metadata stamp
    rec_id = t._publish_tournament_rec(sig)
    assert rec_id
    assert captured["rec"].lot_mult == 1.0
