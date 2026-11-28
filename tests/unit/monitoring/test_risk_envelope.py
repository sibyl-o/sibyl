"""K1 + K2 (DB-10, #2513, umbrella #2520): the Risk and Live heroes judge CURRENT state.

K1. The Risk hero answered "is any book currently outside its risk envelope?" with the
window's historical maximum drawdown against a page constant of 10%: a 21-second
mid-sweep dip (weather_ensemble 15.30% in 7 of 10,000 samples) read BREACH while every
book stood at 7.2-7.7% and no kill switch was tripped. The Live hero read BREACH off a
per-signal LiquidityGate rejection. Now:

- each book's CURRENT drawdown (its last point against the window peak) is compared
  with the limit its own config declares (``[risk] max_drawdown_pct``, the
  RiskManager default when a RiskManager book's config omits it, none for a script
  book), and the book's own kill switch decides the latch;
- the window maximum is reported as history (``window_max_dd_pct``), never as state;
- a gate layer is ``latched`` only for the KillSwitch class; a per-signal rejection is
  ``filtering`` (amber), with its 24h count.

K2. The aggregate underwater curve summed books on exact timestamps (offset stamps
dropped whole books in and out, reaching -108%), and "data age" was the oldest file's
age, so a once-a-day equities ledger turned the page amber. Now the aggregate is a
forward-fill as-of join per venue, and staleness is judged per book against that
book's own write cadence.

Round-1 fold (review_k1k2/ADJUDICATION_R1.md): the current drawdown is on the kill
switch's OWN peak when the checkpoint carries one (a paper re-arm moves that peak, the
window's does not); "all within" never covers an unassessed book; the rejection count
is over the span the capped audit tail covers, never labelled 24h; the copy trader's
``kill_switch_active`` is its daily-loss cutout, never a breach or a latch; a latch is
tracked per source; and no drawdown threshold literal lives in risk.html.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring import books as books_mod
from sibyl.monitoring.books import BOOKS, BROKER_PAPER, LEDGER, PAPER, enumerate_books

REPO = Path(__file__).resolve().parents[3]
NOW = datetime.now(UTC)

# The finding's numbers (risk-01): a 15.30% dip inside the window, 7.24% now.
PEAK, DIP, CURRENT = 100_000, 84_700, 92_760


def _points(values: list[int], *, start: datetime, step_s: int = 60, key: str = "ts") -> list[dict]:
    return [
        {key: (start + timedelta(seconds=step_s * i)).isoformat(), "equity_cents": v}
        for i, v in enumerate(values)
    ]


def _tracker(
    history: list[dict], *, triggered: bool = False, ks: tuple[int, int] | None = None
) -> dict[str, Any]:
    """A PnLTracker checkpoint. ``ks`` = the KillSwitch snapshot's (peak, current):
    ``KillSwitch.snapshot_state`` writes both; a fixture without it has no basis."""
    kill_switch: dict[str, Any] = {"triggered": triggered}
    if ks is not None:
        kill_switch.update(peak_equity_cents=ks[0], current_equity_cents=ks[1])
    return {
        "initial_equity_cents": 100_000,
        "cash_cents": 100_000,
        "realized_pnl_cents": 0,
        "unrealized_pnl_cents": 0,
        "trade_count": 1,
        "winning_trades": 0,
        "positions": {},
        "pnl_history": history,
        "kill_switch": kill_switch,
    }


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project root with no books yet, and an /etc/sibyl stand-in."""
    from sibyl.monitoring.portal_routes import _reset_risk_series_cache

    (tmp_path / "data" / "audit").mkdir(parents=True)
    (tmp_path / "configs").mkdir()
    etc = tmp_path / "etc_sibyl"
    etc.mkdir()
    monkeypatch.setattr(books_mod, "ETC_SIBYL", etc)
    _reset_risk_series_cache()
    return tmp_path


def _config(root: Path, book_key: str, body: str) -> None:
    book = next(b for b in BOOKS if b.key == book_key)
    assert (book.trader_config or book.config) is not None
    path = book.config_path(root, book.trader_config or book.config)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


def _state(root: Path, book_key: str, payload: dict[str, Any]) -> Path:
    book = next(b for b in BOOKS if b.key == book_key)
    path = book.path(root)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def _series(root: Path) -> dict[str, Any]:
    from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

    _reset_risk_series_cache()
    return _compute_risk_series(root, days=30)


def _ensemble(root: Path, *, triggered: bool = False, current: int = CURRENT) -> None:
    _config(root, "weather_ensemble", "[risk]\nmax_drawdown_pct = 0.15\n")
    start = NOW - timedelta(minutes=10)
    _state(
        root,
        "weather_ensemble",
        _tracker(_points([PEAK, DIP, current], start=start), triggered=triggered),
    )


def _ledger_at(t: datetime) -> dict[str, Any]:
    return {
        "cash": 1000.0,
        "holdings": {},
        "nav_history": [{"date": "d", "ts": t.isoformat(), "nav": 25_000.0}],
        "realized_cents": 0,
    }


# ---------------------------------------------------------------------------
# K1: the envelope is CURRENT drawdown against the book's own limit, and its latch
# ---------------------------------------------------------------------------


class TestEnvelope:
    def test_a_past_dip_is_history_not_a_breach(self, root: Path):
        """window max 15.30%, current 7.24%, limit 0.15, not triggered -> not BREACH."""
        _ensemble(root)
        s = _series(root)
        row = {e["strategy"]: e for e in s["strategies"]}["weather_ensemble"]
        assert row["window_max_dd_pct"] == 15.3
        assert row["current_dd_pct"] == 7.24
        assert row["limit_dd_pct"] == 15.0
        assert row["kill_switch_triggered"] is False
        assert row["envelope"] == "ok"
        # Every other book is unassessed here (no data, no config): never "ok".
        assert s["summary"]["envelope_status"] == "partial"
        assert s["summary"]["breaching"] == []
        # The history is still reported, as history.
        assert s["summary"]["worst_dd_pct"] == 15.3

    def test_a_triggered_kill_switch_is_a_breach(self, root: Path):
        _ensemble(root, triggered=True)
        s = _series(root)
        row = {e["strategy"]: e for e in s["strategies"]}["weather_ensemble"]
        assert row["envelope"] == "breach"
        assert s["summary"]["envelope_status"] == "breach"
        assert s["summary"]["breaching"] == ["weather_ensemble"]

    def test_current_drawdown_at_the_limit_is_a_breach_even_unlatched(self, root: Path):
        # 15.00% now against a 0.15 limit: the envelope IS exceeded, latched or not.
        _ensemble(root, current=85_000)
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["current_dd_pct"] == 15.0
        assert row["envelope"] == "breach"

    def test_just_under_the_limit_is_a_warning_not_a_breach(self, root: Path):
        _ensemble(root, current=85_001)
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["envelope"] == "warn"

    def test_half_the_limit_is_where_the_warning_starts(self, root: Path):
        # 7.50% is half of 15%: warn AT it, ok just under it.
        _ensemble(root, current=92_500)
        assert {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"][
            "envelope"
        ] == "warn"
        _ensemble(root, current=92_501)
        assert {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"][
            "envelope"
        ] == "ok"

    def test_the_limit_is_the_books_own_config(self, root: Path):
        # economics' repo config (configs/paper_economics.toml) declares 0.08.
        _config(root, "economics", "[risk]\nmax_drawdown_pct = 0.08\n")
        start = NOW - timedelta(minutes=10)
        _state(root, "economics", _tracker(_points([100_000, 91_000], start=start)))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["economics"]
        assert row["limit_dd_pct"] == 8.0
        assert row["current_dd_pct"] == 9.0
        assert row["envelope"] == "breach"
        assert row["limit_source"] == "configs/paper_economics.toml [risk] max_drawdown_pct"

    def test_a_riskmanager_books_config_without_the_key_takes_the_riskmanager_default(
        self, root: Path
    ):
        from sibyl.config.schema import RiskConfig

        _config(root, "weather_ensemble", "[trader]\npoll_s = 60\n")
        start = NOW - timedelta(minutes=10)
        _state(root, "weather_ensemble", _tracker(_points([PEAK, CURRENT], start=start)))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["limit_dd_pct"] == RiskConfig().max_drawdown_pct * 100
        assert "default" in row["limit_source"]

    def test_the_copy_traders_limit_is_unassessed_its_engine_reads_elsewhere(self, root: Path):
        """copy_cli builds its RiskManager from load_config(None) (the system cascade),
        never its --config: judging it against that file would be a guess."""
        _config(root, "copy_trader", "[risk]\nmax_drawdown_pct = 0.05\n")
        _state(root, "copy_trader", {"initial_equity_cents": 500_000, "kill_switch_active": False})
        absent = {a["strategy"]: a for a in _series(root)["absent"]}
        assert absent["copy_trader"]["limit_dd_pct"] is None
        assert absent["copy_trader"]["limit_source"].startswith("unassessed: ")
        assert "load_config" in absent["copy_trader"]["limit_source"]
        assert absent["copy_trader"]["envelope"] == "unassessed"

    def test_a_script_book_has_no_drawdown_limit_whatever_its_config_says(self, root: Path):
        # VRP runs scripts/paper_vrp.py: no RiskManager reads that [risk] section.
        _config(root, "vrp", "[risk]\nmax_drawdown_pct = 0.05\n")
        start = NOW - timedelta(minutes=10)
        _state(root, "vrp", _tracker(_points([100_000, 80_000], start=start)))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["vrp"]
        assert row["limit_dd_pct"] is None
        assert row["envelope"] == "no-limit"

    def test_an_unreadable_config_is_unassessed_not_a_guess(self, root: Path):
        _config(root, "weather_ensemble", "this is [not toml")
        start = NOW - timedelta(minutes=10)
        _state(root, "weather_ensemble", _tracker(_points([PEAK, 60_000], start=start)))
        s = _series(root)
        row = {e["strategy"]: e for e in s["strategies"]}["weather_ensemble"]
        assert row["limit_dd_pct"] is None
        assert row["limit_source"] == "unassessed: config unreadable"
        assert row["envelope"] == "unassessed"
        un = {u["strategy"]: u for u in s["summary"]["unassessed"]}
        assert un["weather_ensemble"]["reason"] == "config unreadable"

    def test_a_missing_config_is_unassessed(self, root: Path):
        start = NOW - timedelta(minutes=10)
        _state(root, "weather_ensemble", _tracker(_points([PEAK, CURRENT], start=start)))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["limit_source"] == "unassessed: /etc/sibyl/paper_weather_ensemble.toml not found"
        assert row["envelope"] == "unassessed"

    def test_a_ledger_books_latch_is_its_traders_checkpoint(self, root: Path):
        """The value ledger carries no kill switch; the LiveTrader running the book
        checkpoints it to the config's trader.checkpoint_path."""
        _config(root, "equities_30d", "[risk]\nmax_drawdown_pct = 0.2\n")
        ledger = {
            "cash": 1000.0,
            "holdings": {},
            "nav_history": [
                {"date": "d", "ts": (NOW - timedelta(hours=3 - i)).isoformat(), "nav": 25_000.0}
                for i in range(3)
            ],
            "realized_cents": 0,
        }
        _state(root, "equities_30d", ledger)
        ks = root / "data" / "equities_value_30d_checkpoint.json"
        ks.write_text(json.dumps({"kill_switch": {"triggered": True}}))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["equities_30d"]
        assert row["kill_switch_triggered"] is True
        assert row["envelope"] == "breach"

    def test_every_live_book_has_an_envelope_and_absent_ones_say_why(self, root: Path):
        _ensemble(root)
        s = _series(root)
        judged = {e["strategy"]: e["envelope"] for e in s["strategies"]}
        judged.update({a["strategy"]: a["envelope"] for a in s["absent"]})
        assert set(judged) == {b.key for b in enumerate_books()}
        # NFL: no checkpoint, no state: never judged "ok" (no-data once its config is
        # readable; unassessed while it is not).
        assert judged["nfl"] == "unassessed"
        _config(root, "nfl", "[risk]\nmax_drawdown_pct = 0.1\n")
        assert {a["strategy"]: a for a in _series(root)["absent"]}["nfl"]["envelope"] == "no-data"


# ---------------------------------------------------------------------------
# K1: the gate strip: latched vs filtering
# ---------------------------------------------------------------------------


def _seed_risk_checks(root: Path, rows: list[dict]) -> None:
    path = root / "data" / "audit" / "trading_audit.jsonl"
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps({"event_type": "RISK_CHECK", **r}) + "\n")


def _gates(root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from sibyl.monitoring import portal_routes

    monkeypatch.setattr(portal_routes, "_try_pg", lambda: None)
    return portal_routes._read_risk_gates(root)


class TestGates:
    def test_a_liquidity_rejection_is_filtering_never_a_latch(self, root: Path, monkeypatch):
        """live-10: the Live hero read BREACH off one per-signal LiquidityGate reject."""
        ts = (NOW - timedelta(minutes=1)).isoformat()
        _seed_risk_checks(root, [{"timestamp": ts, "layer": "liquidity", "approved": False}])
        g = _gates(root, monkeypatch)
        liq = {x["name"]: x for x in g["layers"]}["LiquidityGate"]
        assert liq["currently_tripped"] is True  # unchanged field, kept for its readers
        assert liq["latched"] is False and liq["filtering"] is True
        assert liq["rejections_in_tail"] == 1
        assert g["n_latched"] == 0 and g["n_filtering"] == 1

    def test_a_kill_switch_rejection_is_the_latch(self, root: Path, monkeypatch):
        ts = (NOW - timedelta(minutes=1)).isoformat()
        row = {"timestamp": ts, "layer": "kill_switch", "approved": False,
               "book_config": "/etc/sibyl/paper_nfl.toml"}  # fmt: skip
        _seed_risk_checks(root, [row])
        g = _gates(root, monkeypatch)
        ks = {x["name"]: x for x in g["layers"]}["KillSwitch"]
        assert ks["latching"] is True and ks["latched"] is True and ks["filtering"] is False
        assert g["n_latched"] == 1 and g["n_filtering"] == 0

    def test_only_the_kill_switch_layer_latches(self, root: Path, monkeypatch):
        g = _gates(root, monkeypatch)
        assert [x["name"] for x in g["layers"] if x["latching"]] == ["KillSwitch"]

    def test_the_24h_count_excludes_older_rejections(self, root: Path, monkeypatch):
        rows = [
            {"timestamp": (NOW - timedelta(hours=25)).isoformat(), "layer": "liquidity", "approved": False},
            {"timestamp": (NOW - timedelta(hours=2)).isoformat(), "layer": "liquidity", "approved": False},
            {"timestamp": (NOW - timedelta(minutes=5)).isoformat(), "layer": "liquidity", "approved": False},
        ]  # fmt: skip
        _seed_risk_checks(root, rows)
        g = _gates(root, monkeypatch)
        liq = {x["name"]: x for x in g["layers"]}["LiquidityGate"]
        assert liq["rejections_in_tail"] == 2
        assert liq["trips_recent"] == 3  # the existing all-window tally is unchanged
        # The tail reaches back past 24 h, so this count IS a 24 h count.
        assert g["rejection_window_complete"] is True and g["rejection_window_s"] == 86_400.0

    def test_a_tail_shorter_than_a_day_says_its_real_span(self, root: Path, monkeypatch):
        """All 7 legs: the tail is capped at 2,000 rows / 5 MB (about 1 h on prod), so a
        "/24h" label over it was false."""
        from sibyl.monitoring import portal_routes

        monkeypatch.setattr(portal_routes, "_try_pg", lambda: None)
        fixed = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC)
        rows = [
            {"timestamp": (fixed - timedelta(minutes=72)).isoformat(), "layer": "liquidity", "approved": False},
            {"timestamp": (fixed - timedelta(minutes=1)).isoformat(), "layer": "liquidity", "approved": False},
        ]  # fmt: skip
        _seed_risk_checks(root, rows)
        g = portal_routes._read_risk_gates(root, now=fixed)
        assert g["rejection_window_s"] == 72 * 60.0
        assert g["rejection_window_complete"] is False
        assert {x["name"]: x for x in g["layers"]}["LiquidityGate"]["rejections_in_tail"] == 2
        assert "rejections_24h" not in {x["name"]: x for x in g["layers"]}["LiquidityGate"]

    def test_an_empty_tail_has_no_window(self, root: Path, monkeypatch):
        g = _gates(root, monkeypatch)
        assert g["rejection_window_s"] is None and g["rejection_window_complete"] is False


class TestLatchPerBook:
    """MUST 5 (K1+K2 R2): every book writes ONE audit file, and a row's strategy is a
    CLASS: NHL, NFL, weather and economics all write "directional". A latch is keyed by
    the BOOK its writer stamped (book_config), so one book's all_passed never clears
    another book's KillSwitch trip."""

    NFL = "/etc/sibyl/paper_nfl.toml"  # NHL's until it retired, 2026-11-28
    WX = "/etc/sibyl/paper_weather_ensemble.toml"

    def _ks(self, t: datetime, **extra: str) -> dict:
        return {"timestamp": t.isoformat(), "layer": "kill_switch", "approved": False,
                "strategy": "directional", **extra}  # fmt: skip

    def _pass(self, t: datetime, **extra: str) -> dict:
        return {"timestamp": t.isoformat(), "layer": "all_passed", "approved": True,
                "strategy": "directional", **extra}  # fmt: skip

    def test_two_books_one_class_never_clear_each_other(self, root: Path, monkeypatch):
        old, new = NOW - timedelta(minutes=5), NOW - timedelta(minutes=1)
        _seed_risk_checks(
            root, [self._ks(old, book_config=self.NFL), self._pass(new, book_config=self.WX)]
        )
        ks = {x["name"]: x for x in _gates(root, monkeypatch)["layers"]}["KillSwitch"]
        assert ks["latched"] is True and ks["tripped_sources"] == ["nfl"]

    def test_the_same_books_pass_clears_its_latch(self, root: Path, monkeypatch):
        old, new = NOW - timedelta(minutes=5), NOW - timedelta(minutes=1)
        _seed_risk_checks(
            root, [self._ks(old, book_config=self.NFL), self._pass(new, book_config=self.NFL)]
        )
        ks = {x["name"]: x for x in _gates(root, monkeypatch)["layers"]}["KillSwitch"]
        assert ks["latched"] is False and ks["tripped_sources"] == []

    def test_the_strategy_class_never_attributes_a_row(self, root: Path, monkeypatch):
        """The R2 repro: a trip then a newer pass, both strategy='directional' with no
        book stamp. Keyed by the class, the pass cleared it; now the trip is no book's
        latch at all, and is shown with its time."""
        old, new = NOW - timedelta(minutes=5), NOW - timedelta(minutes=1)
        _seed_risk_checks(root, [self._ks(old), self._pass(new)])
        g = _gates(root, monkeypatch)
        ks = {x["name"]: x for x in g["layers"]}["KillSwitch"]
        assert ks["latched"] is False and g["n_latched"] == 0
        assert ks["unattributed_trip_ts"] == old.isoformat()

    def test_an_unattributed_trip_is_never_a_latch(self, root: Path, monkeypatch):
        """The LiveTrader's own trip rows carried no domain; until its writer stamps the
        book they are an "unattributed trip, as of T", never any book's latch."""
        t = NOW - timedelta(minutes=3)
        _seed_risk_checks(root, [{"timestamp": t.isoformat(), "layer": "KillSwitch",
                                  "approved": False, "domain": None}])  # fmt: skip
        ks = {x["name"]: x for x in _gates(root, monkeypatch)["layers"]}["KillSwitch"]
        assert ks["latched"] is False and ks["unattributed_trip_ts"] == t.isoformat()
        assert ks["trips_recent"] == 1  # still counted as history

    def test_a_filtering_layer_is_keyed_by_book_too(self, root: Path, monkeypatch):
        old, new = NOW - timedelta(minutes=5), NOW - timedelta(minutes=1)
        rows = [
            {"timestamp": old.isoformat(), "layer": "liquidity", "approved": False,
             "strategy": "directional", "book_config": self.NFL},
            self._pass(new, book_config=self.WX),
        ]  # fmt: skip
        _seed_risk_checks(root, rows)
        liq = {x["name"]: x for x in _gates(root, monkeypatch)["layers"]}["LiquidityGate"]
        assert liq["filtering"] is True and liq["tripped_sources"] == ["nfl"]

    def test_the_writer_stamps_its_book(self, tmp_path: Path):
        """The stamp is written by the trader's own AuditTrail (set_book), and
        create_live_trader wires it with its --config, so every row of a trader's
        process names its book."""
        from sibyl.monitoring.audit_trail import AuditTrail

        trail = AuditTrail(log_path=tmp_path / "a.jsonl")
        trail.log_kill_switch(reason="drawdown", equity_cents=1, trigger_value=0.2)
        trail.set_book(self.NFL)
        trail.log_kill_switch(reason="drawdown", equity_cents=1, trigger_value=0.2)
        trail.close()
        rows = [json.loads(x) for x in (tmp_path / "a.jsonl").read_text().splitlines()]
        assert [r.get("book_config") for r in rows] == [None, None, self.NFL, self.NFL]
        factory = (REPO / "src" / "sibyl" / "cli" / "factory.py").read_text()
        assert "_kill_switch_audit.set_book(config_path)" in factory
        assert "trader._audit.set_book(config_path)" in factory

    def test_book_for_config_maps_each_traders_config(self):
        for_config = books_mod.book_for_config
        assert for_config(self.NFL).key == "nfl"
        assert for_config("/etc/sibyl/paper-equities-alpaca.toml").key == "equities"
        assert for_config("configs/paper_economics.toml").key == "economics"
        assert for_config("/etc/sibyl/unknown.toml") is None
        assert for_config(None) is None and for_config("") is None
        configs = [b.trader_config or b.config for b in BOOKS if (b.trader_config or b.config)]
        assert len(configs) == len(set(configs))  # one book per config


class TestAggregate:
    def test_offset_stamps_never_take_the_aggregate_down(self, root: Path):
        """Two flat books sampled 30 s apart. Summed on exact timestamps each stamp
        holds only ONE book (the old chart: -90% at every other point); as-of, the
        aggregate is flat once both books exist."""
        start = NOW - timedelta(minutes=20)
        _state(root, "economics", _tracker(_points([1_000_000] * 10, start=start)))
        _state(
            root, "futures", _tracker(_points([100_000] * 10, start=start + timedelta(seconds=30)))
        )
        s = _series(root)
        # CONTROL: the fixture does hold the old chart's hazard.
        exact: dict[str, int] = {}
        for st in s["strategies"]:
            for p in st["points"]:
                exact[p["ts"]] = exact.get(p["ts"], 0) + p["equity_cents"]
        peak, worst = 0, 0.0
        for t in sorted(exact):
            peak = max(peak, exact[t])
            worst = min(worst, (exact[t] - peak) / peak)
        assert worst < -0.8
        # The as-of aggregate: never below 0 here, never below -100% anywhere.
        dd = [p["dd"] for p in s["aggregate"][PAPER]]
        assert dd and min(dd) == 0.0
        assert all(-1.0 <= x <= 0.0 for x in dd)

    def test_a_real_drawdown_still_shows(self, root: Path):
        start = NOW - timedelta(minutes=20)
        _state(root, "economics", _tracker(_points([1_000_000, 900_000], start=start)))
        _state(
            root,
            "futures",
            _tracker(_points([100_000, 100_000], start=start + timedelta(seconds=30))),
        )
        dd = [p["dd"] for p in _series(root)["aggregate"][PAPER]]
        # After both books exist: 1.1M peak -> 1.0M = -9.0909%.
        assert min(dd) == pytest.approx(-100_000 / 1_100_000)

    def test_the_venues_are_never_summed(self, root: Path):
        start = NOW - timedelta(minutes=20)
        _state(root, "economics", _tracker(_points([1_000_000] * 3, start=start)))
        mirror = _tracker(_points([10_000_000, 9_000_000, 9_000_000], start=start, key="timestamp"))
        _state(root, "equities", mirror)
        agg = _series(root)["aggregate"]
        assert [p["dd"] for p in agg[PAPER]] == [0.0, 0.0, 0.0]
        assert min(p["dd"] for p in agg[BROKER_PAPER]) == pytest.approx(-0.1)


class TestStaleness:
    def _age(self, path: Path, seconds: float) -> None:
        t = time.time() - seconds
        os.utime(path, (t, t))

    def test_a_daily_ledger_is_not_stale_at_19_hours(self, root: Path):
        """risk-09: data_age_s 70139.1 (19.5 h) came from a once-a-day ledger."""
        start = NOW - timedelta(minutes=10)
        econ = _state(root, "economics", _tracker(_points([100_000] * 2, start=start)))
        ledger = {
            "cash": 1000.0,
            "holdings": {},
            "nav_history": [{"date": "d", "ts": (NOW - timedelta(hours=19)).isoformat(), "nav": 25_000.0}],
            "realized_cents": 0,
        }  # fmt: skip
        led = _state(root, "equities_120d", ledger)
        self._age(econ, 30)
        self._age(led, 70_139.1)
        s = _series(root)
        assert s["summary"]["stale_books"] == []

    def test_a_continuous_book_is_stale_after_an_hour(self, root: Path):
        start = NOW - timedelta(minutes=10)
        econ = _state(root, "economics", _tracker(_points([100_000] * 2, start=start)))
        self._age(econ, 3_601)
        stale = _series(root)["summary"]["stale_books"]
        assert [x["strategy"] for x in stale] == ["economics"]
        assert stale[0]["allowed_s"] == 3_600

    def test_a_daily_ledger_is_stale_once_a_session_passes_unwritten(self, root: Path):
        """Written Mon 2026-10-05 16:30 ET; Tue 10-06 is a session. Fresh through Tue,
        stale from Wed 00:00 ET (a whole session passed with no write)."""
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        written = datetime(2026, 10, 5, 20, 30, tzinfo=UTC)  # 16:30 EDT
        path = _state(root, "equities_120d", _ledger_at(written))
        os.utime(path, (written.timestamp(), written.timestamp()))
        for now, stale in (
            (datetime(2026, 10, 7, 3, 59, 59, tzinfo=UTC), False),  # Tue 23:59:59 EDT
            (datetime(2026, 10, 7, 4, 0, 0, tzinfo=UTC), True),  # Wed 00:00 EDT
        ):
            _reset_risk_series_cache()
            got = _compute_risk_series(root, days=30, now=now)["summary"]["stale_books"]
            assert [x["strategy"] for x in got] == (["equities_120d"] if stale else []), now

    def test_a_ledgers_kill_switch_file_is_its_configs_trader_checkpoint(self):
        import tomllib

        for book in BOOKS:
            if book.parser != LEDGER:
                continue
            assert book.config is not None
            cfg = tomllib.loads((REPO / book.config).read_text())
            assert book.kill_switch_file == cfg.get("trader", {}).get("checkpoint_path"), book.key

    def test_the_repo_configs_limits_read_through(self):
        """Each repo-config book's limit is its config's own [risk] max_drawdown_pct
        (read from the bytes in configs/, never restated here)."""
        import tomllib

        from sibyl.config.schema import RiskConfig

        for book in BOOKS:
            if not (book.config or "").startswith("configs/"):
                continue
            limit, source = books_mod.dd_limit(book, REPO)
            declared = tomllib.loads((REPO / book.config).read_text()).get("risk", {})
            want = declared.get("max_drawdown_pct", RiskConfig().max_drawdown_pct)
            assert limit == want, (book.key, source)

    def test_every_book_declares_a_cadence_tied_to_its_writer(self):
        """The once-a-weekday writers are the value ledgers (their units' timers fire
        Mon-Fri) and the Alpaca snapshot (OnCalendar Mon..Fri 16:30); every other
        book's writer checkpoints each cycle."""
        daily = {b.key for b in BOOKS if b.cadence == books_mod.WEEKDAY_DAILY}
        assert daily == {b.key for b in BOOKS if b.parser == LEDGER} | {"equities"}
        timer = (REPO / "deploy" / "systemd" / "sibyl-equities-snapshot.timer").read_text()
        assert "OnCalendar=Mon..Fri *-*-* 16:30:00 America/New_York" in timer


# ---------------------------------------------------------------------------
# The client renders the server's verdicts (static checks over page source)
# ---------------------------------------------------------------------------

PAGES = REPO / "src" / "sibyl" / "monitoring" / "static" / "portal" / "pages"


class TestPages:
    def test_the_risk_hero_reads_the_server_envelope_never_a_page_constant(self):
        text = (PAGES / "risk.html").read_text()
        assert "s.summary.envelope_status" in text
        assert "worst > 10" not in text
        assert 'note: worst > 10 ? "above 10%"' not in text

    def test_the_breach_pill_has_its_colour_chip(self):
        """risk-08: status 'breach' rendered as bare grey text; no rule existed."""
        css = (
            REPO / "src" / "sibyl" / "monitoring" / "static" / "portal" / "css" / "portal.css"
        ).read_text()
        page = (PAGES / "risk.html").read_text()
        assert ".pu-pill.breach" in css or ".pu-pill.breach" in page

    def test_the_aggregate_chart_draws_the_server_series(self):
        text = (PAGES / "risk.html").read_text()
        assert "s.aggregate" in text
        assert "tsMap[t] = (tsMap[t] || 0) + (p.equity_cents || 0)" not in text

    def test_the_bars_colour_by_each_books_envelope(self):
        text = (PAGES / "risk.html").read_text()
        assert "st.envelope" in text
        assert 'dd > 10 ? "var(--breach)"' not in text

    def test_the_live_hero_breaches_only_on_a_latch(self):
        text = (PAGES / "live.html").read_text()
        assert "l.latched" in text and "l.filtering" in text
        assert "FILTERING" in text


# ---------------------------------------------------------------------------
# The rules at their edges (each pinned from both sides where it has a bound)
# ---------------------------------------------------------------------------


class TestEdges:
    def test_each_writers_kill_switch_shape_is_read(self):
        ks = books_mod.kill_switch_triggered
        assert ks({"kill_switch": {"triggered": True}}) is True  # PnLTracker
        assert ks({"kill_switch": {"triggered": False}}) is False
        assert ks({"kill_switch": {"active": True, "triggered": False}}) is True  # market maker
        assert ks({"kill_switch_state": {"killed": True}}) is True  # OCaml engine
        assert ks({"kill_switch_state": {"killed": False}}) is False
        # The copy trader's top-level flag is its daily-loss cutout, not a latch.
        assert ks({"kill_switch_active": True}) is None
        assert books_mod.daily_loss_cutout({"kill_switch_active": True}) is True
        assert books_mod.daily_loss_cutout({"kill_switch_active": False}) is False
        assert books_mod.daily_loss_cutout({"kill_switch": {"triggered": True}}) is None
        assert ks({"cash": 1}) is None  # a ledger: carries none
        assert ks(["not", "a", "dict"]) is None

    def test_a_boolean_limit_is_not_a_number(self, root: Path):
        from sibyl.config.schema import RiskConfig

        _config(root, "weather_ensemble", "[risk]\nmax_drawdown_pct = true\n")
        book = next(b for b in BOOKS if b.key == "weather_ensemble")
        assert books_mod.dd_limit(book, root)[0] == RiskConfig().max_drawdown_pct

    def test_the_ocaml_engine_gets_no_python_default(self, root: Path):
        _config(root, "dx", "[general]\nmode = 'paper'\n")
        dx = next(b for b in BOOKS if b.key == "dx")
        limit, source = books_mod.dd_limit(dx, root)
        assert limit is None and source.startswith("unassessed: ") and "declares no" in source

    def test_current_drawdown_is_against_the_window_peak_not_the_first_sample(self, root: Path):
        _config(root, "weather_ensemble", "[risk]\nmax_drawdown_pct = 0.15\n")
        start = NOW - timedelta(minutes=10)
        _state(root, "weather_ensemble", _tracker(_points([90_000, PEAK, CURRENT], start=start)))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["current_dd_pct"] == 7.24

    def test_negative_equity_bounds_the_aggregate_at_minus_100(self):
        from sibyl.monitoring.portal_routes import _asof_aggregate

        t0 = NOW - timedelta(minutes=5)
        out = _asof_aggregate([_points([100_000, -50_000], start=t0)])
        assert [p["dd"] for p in out] == [0.0, -1.0]

    def test_the_downsample_keeps_the_deepest_dip(self):
        from sibyl.monitoring.portal_routes import _downsample_keep_deepest

        pts = [
            {"ts": f"2026-10-09T00:{i // 60:02d}:{i % 60:02d}+00:00", "dd": 0.0}
            for i in range(1000)
        ]
        pts[401]["dd"] = -0.5  # off every stride of a 400-point sample
        out = _downsample_keep_deepest(pts, 400)
        assert min(p["dd"] for p in out) == -0.5
        assert [p["ts"] for p in out] == sorted(p["ts"] for p in out)

    def test_no_book_with_data_is_no_data_never_ok(self, root: Path):
        assert _series(root)["summary"]["envelope_status"] == "no-data"

    def test_the_continuous_bound_is_pinned_at_the_instant(self, root: Path):
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        fixed = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC)
        path = _state(
            root, "economics", _tracker(_points([100_000] * 2, start=fixed - timedelta(minutes=5)))
        )
        for age, stale in ((3_600, False), (3_601, True)):
            os.utime(path, (fixed.timestamp() - age, fixed.timestamp() - age))
            _reset_risk_series_cache()
            got = _compute_risk_series(root, days=30, now=fixed)["summary"]["stale_books"]
            assert bool(got) is stale, age

    def test_a_monday_holiday_is_not_a_missed_session(self, root: Path):
        """SHOULD (Grok, DeepSeek): written Fri 2026-09-04 16:30 ET, Mon 09-07 is Labor
        Day. On Tue at 15:00 ET (94.5 h, past the old flat 74 h) it is NOT stale; on
        Wed it is (Tue was a session)."""
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        written = datetime(2026, 9, 4, 20, 30, tzinfo=UTC)
        path = _state(root, "equities_120d", _ledger_at(written))
        os.utime(path, (written.timestamp(), written.timestamp()))
        for now, stale in (
            (datetime(2026, 9, 8, 19, 0, tzinfo=UTC), False),  # Tue 15:00 EDT
            (datetime(2026, 9, 9, 4, 0, tzinfo=UTC), True),  # Wed 00:00 EDT
        ):
            _reset_risk_series_cache()
            got = _compute_risk_series(root, days=30, now=now)["summary"]["stale_books"]
            assert bool(got) is stale, now
            if got:
                assert got[0]["rule"] == "an NYSE session day passed with no write"
        # CONTROL: the same gap over an ordinary Monday is stale on Tuesday.
        written = datetime(2026, 9, 11, 20, 30, tzinfo=UTC)
        os.utime(path, (written.timestamp(), written.timestamp()))
        _reset_risk_series_cache()
        got = _compute_risk_series(root, days=30, now=datetime(2026, 9, 15, 19, 0, tzinfo=UTC))
        assert [x["strategy"] for x in got["summary"]["stale_books"]] == ["equities_120d"]

    def test_a_writer_silent_for_weeks_is_stale(self, root: Path):
        from sibyl.monitoring.portal_routes import _weekday_writer_stale

        now = datetime(2026, 10, 9, 22, 0, tzinfo=UTC)
        assert _weekday_writer_stale((now - timedelta(days=40)).timestamp(), now) is True

    def test_the_24h_rejection_window_is_pinned_at_the_instant(self, root: Path, monkeypatch):
        from sibyl.monitoring import portal_routes

        monkeypatch.setattr(portal_routes, "_try_pg", lambda: None)
        fixed = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC)
        rows = [
            {"timestamp": (fixed - timedelta(hours=24)).isoformat(), "layer": "liquidity", "approved": False},
            {"timestamp": (fixed - timedelta(hours=24, seconds=1)).isoformat(), "layer": "liquidity", "approved": False},
        ]  # fmt: skip
        _seed_risk_checks(root, rows)
        g = portal_routes._read_risk_gates(root, now=fixed)
        assert {x["name"]: x for x in g["layers"]}["LiquidityGate"]["rejections_in_tail"] == 1
        assert g["rejection_window_complete"] is True

    def test_the_complete_window_bound_is_pinned_at_the_instant(self, root: Path, monkeypatch):
        from sibyl.monitoring import portal_routes

        monkeypatch.setattr(portal_routes, "_try_pg", lambda: None)
        fixed = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC)
        for back, complete in (
            (timedelta(hours=24), True),
            (timedelta(hours=24) - timedelta(seconds=1), False),
        ):
            _seed_risk_checks(
                root,
                [{"timestamp": (fixed - back).isoformat(), "layer": "liquidity", "approved": True}],
            )
            g = portal_routes._read_risk_gates(root, now=fixed)
            assert g["rejection_window_complete"] is complete, back

    def test_a_naive_audit_timestamp_reads_as_utc(self, root: Path, monkeypatch):
        from sibyl.monitoring import portal_routes

        monkeypatch.setattr(portal_routes, "_try_pg", lambda: None)
        fixed = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC)
        _seed_risk_checks(
            root, [{"timestamp": "2026-10-09T21:00:00", "layer": "liquidity", "approved": False}]
        )
        g = portal_routes._read_risk_gates(root, now=fixed)
        liq = {x["name"]: x for x in g["layers"]}["LiquidityGate"]
        assert liq["rejections_in_tail"] == 1 and liq["filtering"] is True
        assert g["rejection_window_s"] == 3_600.0

    def test_the_live_hero_counts_only_latched_layers(self):
        text = (PAGES / "live.html").read_text()
        assert "if (l.latched) tripped++;" in text
        assert 'if (status === "tripped") tripped++;' not in text

    def test_a_latched_book_with_no_history_is_still_a_breach(self, root: Path):
        """A book absent from the curves (no samples in the window): its own latch must
        still reach the hero."""
        _state(root, "weather_ensemble", _tracker([], triggered=True))
        s = _series(root)
        absent = {a["strategy"]: a for a in s["absent"]}
        assert absent["weather_ensemble"]["envelope"] == "breach"
        assert absent["weather_ensemble"]["reason"] == "latched (no samples in the 30d window)"
        assert s["summary"]["envelope_status"] == "breach"
        assert s["summary"]["breaching"] == ["weather_ensemble"]

    def test_the_copy_traders_cutout_is_never_a_breach(self, root: Path):
        """MUST 4 (Grok): kill_switch_active is the executor's daily-loss cutout,
        which stays until reset by hand (fold-2); never the RiskManager latch, never a
        breach."""
        from sibyl.monitoring.books import DAILY_LOSS_CUTOUT_LABEL

        _state(root, "copy_trader", {"initial_equity_cents": 500_000, "kill_switch_active": True})
        s = _series(root)
        row = {a["strategy"]: a for a in s["absent"]}["copy_trader"]
        assert row["envelope"] != "breach"
        assert row["kill_switch_triggered"] is None
        assert row["daily_loss_cutout"] is True
        assert s["summary"]["breaching"] == []
        assert s["summary"]["cutouts"] == [
            {"strategy": "copy_trader", "label": DAILY_LOSS_CUTOUT_LABEL}
        ]
        assert DAILY_LOSS_CUTOUT_LABEL == "halted: daily-loss cutout (stays until manually reset)"

    def test_a_plotted_copy_trader_carries_its_cutout_never_a_breach(self, root: Path):
        start = NOW - timedelta(minutes=10)
        state = {**_tracker(_points([500_000, 499_000], start=start)), "kill_switch_active": True}
        state.pop("kill_switch")
        _state(root, "copy_trader", state)
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["copy_trader"]
        assert row["daily_loss_cutout"] is True
        assert row["kill_switch_triggered"] is None
        assert row["envelope"] == "unassessed"

    def test_a_latched_ledger_with_no_ledger_file_reads_latched(self, root: Path):
        """SHOULD (DeepSeek, GLM): its kill switch lives in its LiveTrader checkpoint."""
        (root / "data" / "equities_value_30d_checkpoint.json").write_text(
            json.dumps({"kill_switch": {"triggered": True}})
        )
        row = {a["strategy"]: a for a in _series(root)["absent"]}["equities_30d"]
        assert row["envelope"] == "breach"
        assert row["reason"] == "latched (state file missing)"

    def test_the_risk_hero_is_gated_on_the_envelope_verdict(self):
        text = (PAGES / "risk.html").read_text()
        assert "    if (s && s.summary && s.summary.envelope_status) {" in text
        assert "      const env = s.summary.envelope_status;" in text


# ---------------------------------------------------------------------------
# Fold MUST 1: the envelope shares the kill switch's own basis
# ---------------------------------------------------------------------------


class TestKillSwitchBasis:
    def test_a_rearmed_book_is_judged_on_its_kill_switchs_peak(self, root: Path):
        """OpenAI HIGH (repro): paper_killswitch_daily_reset re-arms a book with
        rebase_for_paper_reset (peak := current); pnl_history keeps the old peak. On
        [100000, 84000, 84000] with KS peak 84000 the window read BREACH at 16% while
        the kill switch measured 0%."""
        _config(root, "weather_ensemble", "[risk]\nmax_drawdown_pct = 0.15\n")
        start = NOW - timedelta(minutes=10)
        values = [100_000, 84_000, 84_000]
        _state(
            root,
            "weather_ensemble",
            _tracker(_points(values, start=start), ks=(84_000, 84_000)),
        )
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["envelope"] == "ok"
        assert row["current_dd_pct"] == 0.0
        assert row["dd_basis"] == "kill_switch_peak"
        assert row["ks_peak_equity_cents"] == 84_000
        assert row["window_max_dd_pct"] == 16.0  # the history is still there
        # CONTROL: the same window with no kill-switch basis reads the window peak.
        _state(root, "weather_ensemble", _tracker(_points(values, start=start)))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["envelope"] == "breach"
        assert row["dd_basis"] == "window_peak"
        assert row["dd_basis_label"] == "vs 30d window peak"

    def test_a_peak_older_than_the_window_still_counts(self, root: Path):
        """Gemini CRITICAL: a true peak before the window dropped out of the window's
        peak; the kill switch still holds it."""
        _config(root, "weather_ensemble", "[risk]\nmax_drawdown_pct = 0.15\n")
        start = NOW - timedelta(minutes=10)
        _state(
            root,
            "weather_ensemble",
            _tracker(_points([90_000, 88_000], start=start), ks=(110_000, 88_000)),
        )
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["current_dd_pct"] == 20.0
        assert row["envelope"] == "breach"

    def test_the_ocaml_engines_kill_switch_state_is_its_basis(self):
        raw = {
            "kill_switch_state": {
                "killed": False,
                "peak_equity_cents": 100,
                "current_equity_cents": 90,
            }
        }
        assert books_mod.kill_switch_basis(raw) == (100, 90)

    def test_a_basis_needs_a_positive_integer_peak(self):
        basis = books_mod.kill_switch_basis
        assert basis({"kill_switch": {"peak_equity_cents": 0, "current_equity_cents": 0}}) is None
        assert basis({"kill_switch": {"peak_equity_cents": 1, "current_equity_cents": 0}}) == (1, 0)
        assert (
            basis({"kill_switch": {"peak_equity_cents": True, "current_equity_cents": 1}}) is None
        )
        assert (
            basis({"kill_switch": {"peak_equity_cents": 10, "current_equity_cents": False}}) is None
        )
        assert (
            basis({"kill_switch": {"peak_equity_cents": 10.0, "current_equity_cents": 9}}) is None
        )
        assert basis({"kill_switch": {"triggered": False}}) is None
        assert basis([1]) is None

    def test_a_ledger_is_judged_on_its_window_even_if_its_trader_has_a_basis(self, root: Path):
        """A value ledger's LiveTrader is headless: its kill switch's equity is not the
        ledger's NAV, so the ledger keeps the window basis, labelled."""
        _config(root, "equities_30d", "[risk]\nmax_drawdown_pct = 0.2\n")
        ledger = {
            "cash": 1000.0,
            "holdings": {},
            "nav_history": [
                {"date": "d", "ts": (NOW - timedelta(hours=3 - i)).isoformat(), "nav": v}
                for i, v in enumerate([25_000.0, 20_000.0])
            ],
            "realized_cents": 0,
        }
        _state(root, "equities_30d", ledger)
        (root / "data" / "equities_value_30d_checkpoint.json").write_text(
            json.dumps(
                {
                    "kill_switch": {
                        "triggered": False,
                        "peak_equity_cents": 100,
                        "current_equity_cents": 100,
                    }
                }
            )
        )
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["equities_30d"]
        assert row["dd_basis"] == "window_peak"
        assert row["current_dd_pct"] == 20.0
        assert row["envelope"] == "breach"

    def test_equity_above_the_checkpointed_peak_is_no_drawdown(self, root: Path):
        _config(root, "weather_ensemble", "[risk]\nmax_drawdown_pct = 0.15\n")
        start = NOW - timedelta(minutes=10)
        _state(
            root,
            "weather_ensemble",
            _tracker(_points([100_000, 101_000], start=start), ks=(100_000, 101_000)),
        )
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["current_dd_pct"] == 0.0 and row["envelope"] == "ok"

    def test_an_absent_book_with_a_basis_is_still_assessed(self, root: Path):
        _config(root, "weather_ensemble", "[risk]\nmax_drawdown_pct = 0.15\n")
        _state(root, "weather_ensemble", _tracker([], ks=(100_000, 80_000)))
        row = {a["strategy"]: a for a in _series(root)["absent"]}["weather_ensemble"]
        assert row["current_dd_pct"] == 20.0 and row["envelope"] == "breach"

    def test_the_kill_switchs_limit_is_unscaled(self):
        """The basis is shared only while KillSwitch.effective_drawdown_limit equals
        max_drawdown_pct: the vol scale is 1.0 because nothing calls set_realized_vol."""
        import ast

        callers = []
        for base in ("src", "scripts"):
            for path in (REPO / base).rglob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "set_realized_vol"
                    ):
                        callers.append(f"{path.relative_to(REPO)}:{node.lineno}")
        assert callers == []


# ---------------------------------------------------------------------------
# Fold MUST 2: never "all within" with an unassessed book
# ---------------------------------------------------------------------------


class TestAssessed:
    def test_ok_only_when_every_book_with_a_limit_is_assessed(self, root: Path, monkeypatch):
        """OpenAI HIGH (repro): envelope_status counted only books with data and a
        limit, so "all within" covered books it never judged."""
        books = {b.key: b for b in BOOKS}
        _ensemble(root)
        monkeypatch.setattr(
            books_mod, "enumerate_books", lambda **_: (books["weather_ensemble"], books["vrp"])
        )
        s = _series(root)
        # VRP has no state and no limit (a script): it does not block "ok".
        assert s["summary"]["envelope_status"] == "ok"
        assert s["summary"]["no_limit"] == [] and s["summary"]["unassessed"] == []
        # M counts only books with a risk engine: VRP (a script) is not in it (fold-2).
        assert (s["summary"]["n_assessed"], s["summary"]["n_books"]) == (1, 1)
        # Add a RiskManager book with no data: no longer "ok".
        monkeypatch.setattr(
            books_mod,
            "enumerate_books",
            lambda **_: (books["weather_ensemble"], books["vrp"], books["futures"]),
        )
        _config(root, "futures", "[risk]\nmax_drawdown_pct = 0.1\n")
        s = _series(root)
        assert s["summary"]["envelope_status"] == "partial"
        assert s["summary"]["unassessed"] == [
            {"strategy": "futures", "envelope": "no-data", "reason": "state file missing"}
        ]

    def test_a_breach_still_wins_over_unassessed_books(self, root: Path):
        _ensemble(root, triggered=True)
        s = _series(root)
        assert s["summary"]["envelope_status"] == "breach"
        # A breach IS an assessment: never listed as unassessed.
        assert s["summary"]["n_assessed"] == 1
        assert "weather_ensemble" not in {u["strategy"] for u in s["summary"]["unassessed"]}

    def test_the_script_books_hold_no_limit(self, root: Path):
        """The econ market maker and VRP run scripts with no RiskManager: no limit to
        judge, so never unassessed, whatever their files say."""
        start = NOW - timedelta(minutes=10)
        for key in ("mm_economics", "vrp"):
            _state(root, key, _tracker(_points([100_000, 99_000], start=start)))
        s = _series(root)
        assert {"mm_economics", "vrp"} <= set(s["summary"]["no_limit"])
        assert not {"mm_economics", "vrp"} & {u["strategy"] for u in s["summary"]["unassessed"]}
        assert {b.key for b in BOOKS if not b.risk_engine} == {"mm_economics", "vrp"}

    def test_a_script_book_with_a_series_is_listed_as_no_limit(self, root: Path):
        start = NOW - timedelta(minutes=10)
        _state(root, "vrp", _tracker(_points([100_000, 99_000], start=start)))
        s = _series(root)
        assert "vrp" in s["summary"]["no_limit"]
        assert "vrp" not in {u["strategy"] for u in s["summary"]["unassessed"]}


# ---------------------------------------------------------------------------
# Fold: the pages render the verdicts (static checks over page source)
# ---------------------------------------------------------------------------

_NUM = r"-?(?:\d+(?:\.\d+)?|\.\d+)"
#: A comparison with a numeric literal on the right, or (fold-2 SHOULD) on the left;
#: leading-dot decimals (``.10``) included. A named constant (``const X = 10`` then
#: ``v > X``) is NOT caught: a declared gap (a literal scan cannot follow a binding).
_LITERAL_CMP = re.compile(r"([\w.\[\]()\"]+)\s*(>=|<=|>|<)\s*(" + _NUM + r")(?![\w.])")
_REVERSED_CMP = re.compile(
    r"(?<![\w.\]\)])(" + _NUM + r")\s*(>=|<=|>|<)\s*([A-Za-z_(][\w.\[\]()]*)"
)
#: Every non-zero numeric comparison risk.html may hold: none is a drawdown threshold.
_RISK_PAGE_LITERALS = sorted(
    ["concPct > 20", "concPct > 20", "(pts.length < 2", "agg[v.key].length >= 2", "v > 1"]
)


def _literal_comparisons(text: str) -> list[str]:
    fwd = [m.group(0) for m in _LITERAL_CMP.finditer(text) if float(m.group(3)) != 0]
    rev = [m.group(0) for m in _REVERSED_CMP.finditer(text) if float(m.group(1)) != 0]
    return sorted(fwd + rev)


class TestFoldPages:
    def test_no_drawdown_threshold_literal_lives_in_risk_html(self):
        """MUST 6: the Strategy-detail drawdown cell coloured the window worst by page
        constants (>10 red, >5 amber). Every non-zero literal comparison on the page
        is declared, and none is a drawdown threshold."""
        text = (PAGES / "risk.html").read_text()
        assert _literal_comparisons(text[text.index("<script") :]) == _RISK_PAGE_LITERALS

    def test_the_scan_sees_the_old_ladder(self):
        """CONTROL: the scan flags the ladder it replaced."""
        old = 'const cls = v > 10 ? "neg" : v > 5 ? "warn" : "muted";'
        assert _literal_comparisons(old) == ["v > 10", "v > 5"]
        # fold-2: reversed operands and leading-dot decimals are seen too.
        assert _literal_comparisons("if (10 < v || .05 <= dd || v > .1) x();") == [
            ".05 <= dd",
            "10 < v",
            "v > .1",
        ]

    def test_the_detail_cell_is_the_window_worst_coloured_by_envelope(self):
        text = (PAGES / "risk.html").read_text()
        assert 'key: "dd_pct", label: "Window worst"' in text
        assert (
            'const cls = r.envelope === "breach" ? "neg" : r.envelope === "warn" ? "warn" : "muted";'
            in text
        )

    def test_the_risk_hero_never_says_ok_over_unassessed_books(self):
        text = (PAGES / "risk.html").read_text()
        assert 'if (worstStatus === "ok" && unassessedHero) worstStatus = "partial";' in text
        assert '" of " + (s.summary.n_books || 0) + " assessed"' in text

    def test_the_cutout_and_the_challenger_share_are_labelled(self):
        risk = (PAGES / "risk.html").read_text()
        assert "s.summary.cutouts" in risk
        assert "total_equity_cents_challenger" in risk
        live = (PAGES / "live.html").read_text()
        assert "r.daily_loss_cutout" in live and 'cls: "pu-pill warn", text: e.cutout' in live
        # Strategies and Settings show the server's status, which IS the cutout's label
        # while it holds, styled as a halt (never HALTED's count).
        strategies = (PAGES / "strategies.html").read_text()
        assert "s.halted_str.startsWith('halted:')" in strategies
        # The hero counts a cutout in its own bucket: never HALTED, never "no readable
        # kill switch".
        assert (
            'const cutout  = strategies.filter(s => ksStatus(s).startsWith("halted:")).length;'
            in strategies
        )
        assert "const other   = total - halted - armed - cutout;" in strategies
        paper = (PAGES / "paper-trading.html").read_text()
        assert (
            'if (st.startsWith("halted:")) return el("span", { cls: "pu-pill warn", text: st });'
            in paper
        )
        assert (
            '_verdict.cutout = displayed.filter(r => ptStatus(r).startsWith("halted:")).length;'
            in paper
        )
        assert 'st.startsWith("halted:")' in (PAGES / "settings.html").read_text()

    def test_the_live_gate_label_says_its_real_window(self):
        text = (PAGES / "live.html").read_text()
        assert "l.rejections_in_tail" in text and "data.rejection_window_complete" in text
        assert '"/24h"' in text  # only when the window IS complete
        assert "rejections_24h" not in text


class TestDeclaredLatch:
    def test_a_book_that_persists_no_latch_reports_none_on_risk(self, root: Path):
        """B1 fold-2's declaration (Book.latch) reaches the Risk series: the econ MM's
        and the Alpaca snapshot's constant kill_switch blocks are not latches."""
        start = NOW - timedelta(minutes=10)
        _state(root, "mm_economics", _tracker(_points([100_000, 99_000], start=start)))
        mirror = _tracker(_points([10_000_000, 9_990_000], start=start, key="timestamp"))
        _state(root, "equities", mirror)
        _state(root, "economics", _tracker(_points([100_000, 99_000], start=start)))
        rows = {e["strategy"]: e for e in _series(root)["strategies"]}
        assert rows["mm_economics"]["kill_switch_triggered"] is None
        assert rows["equities"]["kill_switch_triggered"] is None
        # CONTROL: a book whose state carries its latch reports it (the same block).
        assert rows["economics"]["kill_switch_triggered"] is False


class TestCutoutTruth:
    """MUST 4 (K1+K2 R2): the copy trader's cutout, told from its writer's behaviour,
    and counted as the halt it is."""

    def test_the_cutout_stays_until_reset_by_hand(self, tmp_path: Path):
        """Through the WRITER's own code path: _filter_signal returns on the flag before
        _check_kill_switch can reach its day-roll reset, and _load_pnl_state restores the
        flag after a restart. So "resets at UTC day roll" was false."""
        from sibyl.execution.copy_trade_executor import CopyExecutorConfig, CopyTradeExecutor
        from sibyl.monitoring.books import DAILY_LOSS_CUTOUT_LABEL

        cfg = CopyExecutorConfig(max_daily_loss_cents=500, ipc_dir=str(tmp_path))
        ex = CopyTradeExecutor(config=cfg)
        ex._daily_pnl_reset_day = datetime.now(UTC).strftime("%Y-%m-%d")
        ex._daily_pnl_cents = -600
        assert ex._filter_signal(None) == "kill_switch"  # type: ignore[arg-type]
        assert ex._kill_switch_active is True
        ex._daily_pnl_reset_day = "2000-01-01"  # a UTC day roll has passed
        assert ex._filter_signal(None) == "kill_switch"  # type: ignore[arg-type]
        assert ex._kill_switch_active is True  # never reset by the roll
        restarted = CopyTradeExecutor(config=cfg)  # _load_pnl_state on construction
        assert restarted._kill_switch_active is True
        assert DAILY_LOSS_CUTOUT_LABEL == "halted: daily-loss cutout (stays until manually reset)"

    def test_the_cutout_is_listed_as_a_halt(self, monkeypatch):
        """/api/portal/halts/active listed ('Copy trader', 'auto') before K1+K2 and dropped
        it after: it is back, as a cutout."""
        from sibyl.monitoring import decision_support
        from sibyl.monitoring.books import DAILY_LOSS_CUTOUT_LABEL

        monkeypatch.setattr(decision_support, "_fetch_latest_trips_from_pg", lambda d: {})
        monkeypatch.setattr(decision_support, "_halt_dir", lambda: Path("/nonexistent-halts"))
        states = [
            {"label": "Copy trader", "domain": "copy", "kill_switch_active": False,
             "daily_loss_cutout": True, "state_age_s": 30},
            {"label": "NHL", "domain": "nhl", "kill_switch_active": False,
             "daily_loss_cutout": None},
        ]  # fmt: skip
        halts = decision_support.list_active_halts(paper_states=states)
        rows = [h.to_dict() for h in halts]
        assert [(r["strategy"], r["halt_type"], r["reason"]) for r in rows] == [
            ("Copy trader", "cutout", DAILY_LOSS_CUTOUT_LABEL)
        ]

    def test_every_halt_surface_counts_the_cutout(self):
        """Live hero, Paper Trading hero, Settings card: counted as a halt, labelled as
        the cutout, never a BREACH by itself."""
        live = (PAGES / "live.html").read_text()
        # The Live page names the halts list `halts` and returns its verdict from
        # heroVerdict (INC, rebased onto this fold).
        assert '_verdict.cutouts = halts.filter(h => h.halt_type === "cutout").length;' in live
        assert "_verdict.halts = halts.length - _verdict.cutouts;" in live
        assert 'return { state: "HALTED (CUTOUT)",' in live
        paper = (PAGES / "paper-trading.html").read_text()
        assert 'state = "HALTED (CUTOUT)";' in paper
        assert '" cut out (daily-loss' not in paper  # no longer an "unreadable" book
        settings = (PAGES / "settings.html").read_text()
        assert "value: `${halted + cutout} / ${total}`," in settings
        for page in (
            "live.html",
            "paper-trading.html",
            "settings.html",
            "strategies.html",
            "risk.html",
        ):
            assert "UTC day roll" not in (PAGES / page).read_text(), page

    def test_paper_status_never_shows_a_cutout_armed(self):
        from sibyl.cli.paper_cli import _summarize
        from sibyl.monitoring.books import DAILY_LOSS_CUTOUT_LABEL

        rows = [{"kill_switch_status": DAILY_LOSS_CUTOUT_LABEL}, {"kill_switch_status": "ARMED"}]
        summ = _summarize(rows)
        assert (summ["n_books_armed"], summ["n_cut_out"], summ["n_halted"]) == (1, 1, 0)
        text = (REPO / "src" / "sibyl" / "cli" / "paper_cli.py").read_text()
        assert (
            'else f"[yellow]{status}[/yellow]"\n            if status.startswith("halted:")' in text
        )

    def test_the_limit_states_its_basis(self, root: Path):
        _ensemble(root)
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["limit_basis"] == "per its --config only (the load_config cascade is not read)"
        absent = {a["strategy"]: a for a in _series(root)["absent"]}
        assert absent["nfl"]["limit_basis"] is None  # unassessed: no limit, no basis
