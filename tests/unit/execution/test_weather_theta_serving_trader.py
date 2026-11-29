"""RSI S3 in the trader: θ serving never touches the cohort, attributes its rows to θ,
and never reaches the kill switch.

- HARD: θ never writes the weather model's ``_cell_memo``. The baseline recorder reads it,
  and the cohort (hence the tournament and the S2' live gate) must keep recording the
  INCUMBENT's cells; a cohort of θ's numbers would score θ on top of θ.
- A θ-served decision row lands in the ledger as ``p_yes`` under θ's registry model_id,
  while the book's own identity (and recovery scope) stays ``weather_v2``; the incumbent's
  row for the same contract is never suppressed by θ's, nor the reverse.
- A HOLD (or a sidecar fault) is a state: the poll cycle completes and nothing counts
  toward ``max_consecutive_errors``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather import theta_serving as ts
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.execution import live_trader as lt
from sibyl.learning.prob_convention import WEATHER_BASELINE_BASIS
from sibyl.markets.base import Side
from sibyl.trading.directional import CachedPrediction
from sibyl.trading.signal import Signal

from ..learning.test_prob_convention import _Db
from ..learning.test_prob_convention import _trader as _ledger_trader
from .test_live_trader import _make_trader

pytestmark = pytest.mark.anyio

DAY = "26NOV30"
LEGS = tuple(f"KXHIGHNY-{DAY}-{leg}" for leg in ("T55", "B55.5", "B57.5", "T58"))
A, B, C, D = LEGS
P_INC = {A: 0.10, B: 0.25, C: 0.35, D: 0.20}
BOOK = {A: (8, 10), B: (30, 34), C: (40, 44), D: (0, 30)}
BEFORE = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
THETA_ID = "weather_blend_459dd56fdedc"
STAMP = {
    "model_id": THETA_ID,
    "model_version": 1,
    "predictor_digest": "459dd56fdedc" + "0" * 52,
}


def _threshold(cid: str) -> float:
    meta = WeatherContractParser().parse(cid)
    assert meta is not None, cid
    return float(meta.extra["threshold"])


class _Model:
    """The surface the recorder reads (``_cell_memo``), written the way
    ``WeatherPredictionModel.predict_full`` writes it: the incumbent's placed-cell mass."""

    KEY = ("NY", "2026-11-30", "daily_high", 56.0, 3.0, 7)

    def __init__(self) -> None:
        self._cell_memo: dict[tuple, dict[float, float]] = {}

    def predict(self, cid: str) -> CachedPrediction:
        self._cell_memo.setdefault(self.KEY, {})[_threshold(cid)] = P_INC[cid]
        return CachedPrediction(
            cache_key=cid,
            probability=P_INC[cid],
            confidence=0.8,
            full_output={
                "probability": P_INC[cid],
                "confidence": 0.8,
                "yes_prob_attested_by": "weather.partition_cell_mass",
            },
        )


def _recorder(monkeypatch: pytest.MonkeyPatch, model: _Model) -> Any:
    """A trader with only what the baseline recorder and the quote reader touch."""
    t = lt.LiveTrader.__new__(lt.LiveTrader)
    t._config = SimpleNamespace(contract_ids=list(LEGS))
    t._domain_registry = SimpleNamespace(get_model=lambda d: model, registered_domains=["weather"])
    t._quote_quality_info = lambda cid: {
        "source": "kalshi_live",
        "bid_cents": BOOK[cid][0],
        "ask_cents": BOOK[cid][1],
        "updated_at": BEFORE - timedelta(seconds=5),
        "age_s": 5.0,
        "fresh": True,
    }
    t.recorded = []

    def _record(sig: Any) -> str:
        t.recorded.append(sig)
        return f"pid{len(t.recorded)}"

    t._record_alpha_prediction = _record
    t._weather_observed = None
    t._weather_snapshots = None
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: 7, raising=False)
    monkeypatch.setattr(lt, "_wx_baseline_now", lambda: BEFORE)
    return t


def _theta_registry(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    from ..research.test_weather_challenger import _register, _setup
    from ..research.test_weather_theta_serving import THETA, _parent

    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, *THETA)
    reg.register(_parent())
    reg.promote(spec.name, "paper_active")
    return reg, spec.name


def test_theta_never_writes_the_cell_memo_and_the_cohort_records_the_incumbent(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, _name = _theta_registry(tmp_path, monkeypatch)
    model = _Model()
    t = _recorder(monkeypatch, model)
    server = ts.ThetaServer(
        registry_factory=lambda: reg, capability_path=None, clock=lambda: BEFORE
    )
    server.bind_predictor(model.predict)
    server.bind_quote(t._weather_observed_quote)
    server.maybe_reload()
    server.begin_cycle(LEGS, generation=7, now=BEFORE)
    served = {cid: server.serve(cid, model.predict(cid)) for cid in LEGS}
    theta_p = {c: s.prediction.probability for c, s in served.items() if s.code == "served"}
    assert set(theta_p) == {A, B, C}
    assert all(theta_p[c] != P_INC[c] for c in theta_p), "a θ equal to the incumbent proves nothing"
    # The memo holds the incumbent's cells, and only them.
    assert model._cell_memo == {_Model.KEY: {_threshold(c): P_INC[c] for c in LEGS}}

    t._record_weather_baseline_observations()
    recorded = {s.contract_id: s for s in t.recorded}
    assert set(recorded) == {A, B, C}  # D is one-sided: the cohort never records it
    assert {c: s.model_prob for c, s in recorded.items()} == {c: P_INC[c] for c in (A, B, C)}
    for s in recorded.values():
        assert s.metadata["prob_convention_basis"] == WEATHER_BASELINE_BASIS
        assert ts.THETA_SERVED_KEY not in s.metadata


def _theta_signal(*, theta: bool, p: float = 0.26) -> Signal:
    meta: dict[str, Any] = {
        "forecast_prob": p,
        "prob_convention": "p_yes",
        "prob_convention_basis": "writer:directional/"
        + (ts.SERVING_ATTESTATION if theta else "weather.partition_cell_mass"),
    }
    if theta:
        meta[ts.THETA_SERVED_KEY] = {**STAMP, "incumbent_p_yes": 0.25}
    sig = Signal(
        contract_id=B,
        side=Side.YES,
        quantity=3,
        price_cents=34,
        edge_cents=4,
        model_prob=p,
        confidence=0.8,
        strategy="directional",
        domain="weather",
        metadata=meta,
    )
    sig.created_at = BEFORE
    return sig


def _ledger(db: _Db) -> Any:
    trader = _ledger_trader(db, model_id="weather_v2")
    trader._alpha_model_cache[THETA_ID] = (1, f"models/{THETA_ID}")
    return trader


def test_a_theta_served_row_lands_p_yes_under_thetas_model_id() -> None:
    db = _Db()
    trader = _ledger(db)
    assert trader._record_alpha_prediction(_theta_signal(theta=True)) is not None
    (row,) = db.rows
    assert (row["model_id"], row["model_version"]) == (THETA_ID, 1)
    assert row["prob_convention"] == "p_yes"
    assert row["prob_convention_basis"] == f"writer:directional/{ts.SERVING_ATTESTATION}"
    assert row["predicted_prob"] == pytest.approx(0.26)
    # The book's own identity, and so its recovery scope, is unchanged.
    assert trader._ledger_model_id() == "weather_v2"


def test_the_incumbents_row_and_thetas_row_for_one_contract_both_land_once() -> None:
    db = _Db()
    trader = _ledger(db)
    assert trader._record_alpha_prediction(_theta_signal(theta=False, p=0.25)) is not None
    assert trader._record_alpha_prediction(_theta_signal(theta=True)) is not None
    assert trader._record_alpha_prediction(_theta_signal(theta=True)) is None  # record-once
    assert trader._record_alpha_prediction(_theta_signal(theta=False, p=0.25)) is None
    assert [r["model_id"] for r in db.rows] == ["weather_v2", THETA_ID]
    assert trader._forecast_seen == {B, f"{B}@{THETA_ID}"}


def test_an_unstamped_signal_keeps_the_books_identity() -> None:
    db = _Db()
    assert _ledger(db)._record_alpha_prediction(_theta_signal(theta=False)) is not None
    assert db.rows[0]["model_id"] == "weather_v2"


# ── the poll cycle: a HOLD, or a sidecar fault, never reaches the kill switch ──────────


@pytest.mark.parametrize("fault", ["registry_down", "sidecar_raises"])
async def test_a_hold_never_counts_toward_the_kill_switch(fault: str) -> None:
    trader, mocks = _make_trader()
    if fault == "registry_down":

        def down() -> Any:
            raise OSError("registry backend unavailable")

        server: Any = ts.ThetaServer(registry_factory=down, capability_path=None)
    else:
        server = MagicMock()
        server.maybe_reload.side_effect = RuntimeError("reload blew up")
        server.begin_cycle.side_effect = RuntimeError("begin blew up")
    trader._theta_server = server
    await trader.start()
    try:
        for _ in range(12):
            await trader._poll_cycle()
    finally:
        await trader.stop()
    mocks["risk_manager"].record_api_error.assert_not_called()
    assert mocks["strategy"].on_market_data.await_count == 12  # every cycle completed
    if fault == "registry_down":
        assert server.mode is ts.Mode.HOLD and server.resolution.code == "registry_unreadable"


def test_set_theta_server_refuses_a_strategy_that_cannot_apply_it() -> None:
    trader, _mocks = _make_trader()
    server = ts.ThetaServer(registry_factory=lambda: None, capability_path=None)
    assert trader.set_theta_server(server) is False
    assert trader._theta_server is None
