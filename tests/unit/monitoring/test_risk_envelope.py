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
"""

from __future__ import annotations

import json
import os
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


def _tracker(history: list[dict], *, triggered: bool = False) -> dict[str, Any]:
    return {
        "initial_equity_cents": 100_000,
        "cash_cents": 100_000,
        "realized_pnl_cents": 0,
        "unrealized_pnl_cents": 0,
        "trade_count": 1,
        "winning_trades": 0,
        "positions": {},
        "pnl_history": history,
        "kill_switch": {"triggered": triggered},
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
    assert book.config is not None
    path = book.config_path(root)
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
        assert s["summary"]["envelope_status"] == "ok"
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

        _config(root, "copy_trader", "[copy]\nbankroll_cents = 500000\n")
        _state(root, "copy_trader", {"initial_equity_cents": 500_000, "kill_switch_active": False})
        absent = {a["strategy"]: a for a in _series(root)["absent"]}
        assert absent["copy_trader"]["limit_dd_pct"] == RiskConfig().max_drawdown_pct * 100
        assert "default" in absent["copy_trader"]["limit_source"]

    def test_a_script_book_has_no_drawdown_limit_whatever_its_config_says(self, root: Path):
        # VRP runs scripts/paper_vrp.py: no RiskManager reads that [risk] section.
        _config(root, "vrp", "[risk]\nmax_drawdown_pct = 0.05\n")
        start = NOW - timedelta(minutes=10)
        _state(root, "vrp", _tracker(_points([100_000, 80_000], start=start)))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["vrp"]
        assert row["limit_dd_pct"] is None
        assert row["envelope"] == "no-limit"

    def test_an_unreadable_config_is_no_limit_not_a_guess(self, root: Path):
        _config(root, "weather_ensemble", "this is [not toml")
        start = NOW - timedelta(minutes=10)
        _state(root, "weather_ensemble", _tracker(_points([PEAK, 60_000], start=start)))
        row = {e["strategy"]: e for e in _series(root)["strategies"]}["weather_ensemble"]
        assert row["limit_dd_pct"] is None
        assert row["limit_source"] == "config unreadable"
        assert row["envelope"] == "no-limit"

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
        # NFL: no checkpoint, no state: never judged "ok".
        assert judged["nfl"] == "no-data"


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
        assert liq["rejections_24h"] == 1
        assert g["n_latched"] == 0 and g["n_filtering"] == 1

    def test_a_kill_switch_rejection_is_the_latch(self, root: Path, monkeypatch):
        ts = (NOW - timedelta(minutes=1)).isoformat()
        _seed_risk_checks(root, [{"timestamp": ts, "layer": "kill_switch", "approved": False}])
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
        liq = {x["name"]: x for x in _gates(root, monkeypatch)["layers"]}["LiquidityGate"]
        assert liq["rejections_24h"] == 2
        assert liq["trips_recent"] == 3  # the existing all-window tally is unchanged


# ---------------------------------------------------------------------------
# K2: the aggregate is an as-of join per venue; staleness is per book
# ---------------------------------------------------------------------------


class TestAggregate:
    def test_offset_stamps_never_take_the_aggregate_down(self, root: Path):
        """Two flat books sampled 30 s apart. Summed on exact timestamps each stamp
        holds only ONE book (the old chart: -90% at every other point); as-of, the
        aggregate is flat once both books exist."""
        start = NOW - timedelta(minutes=20)
        _state(root, "economics", _tracker(_points([1_000_000] * 10, start=start)))
        _state(root, "nhl", _tracker(_points([100_000] * 10, start=start + timedelta(seconds=30))))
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
            root, "nhl", _tracker(_points([100_000, 100_000], start=start + timedelta(seconds=30)))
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

    def test_a_daily_ledger_is_stale_after_a_long_weekend(self, root: Path):
        ledger = {
            "cash": 1000.0,
            "holdings": {},
            "nav_history": [{"date": "d", "ts": (NOW - timedelta(hours=80)).isoformat(), "nav": 25_000.0}],
            "realized_cents": 0,
        }  # fmt: skip
        led = _state(root, "equities_120d", ledger)
        self._age(led, 75 * 3_600)
        stale = _series(root)["summary"]["stale_books"]
        assert [x["strategy"] for x in stale] == ["equities_120d"]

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
        assert ks({"kill_switch_active": True}) is True  # copy trader
        assert ks({"kill_switch_active": False}) is False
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
        assert limit is None and "declares no" in source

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

    def test_the_weekday_daily_bound_is_pinned_at_the_instant(self, root: Path):
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        fixed = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC)
        ledger = {
            "cash": 1000.0,
            "holdings": {},
            "nav_history": [{"date": "d", "ts": (fixed - timedelta(hours=1)).isoformat(), "nav": 25_000.0}],
            "realized_cents": 0,
        }  # fmt: skip
        path = _state(root, "equities_120d", ledger)
        for age, stale in ((74 * 3_600, False), (74 * 3_600 + 1, True), (73 * 3_600, False)):
            os.utime(path, (fixed.timestamp() - age, fixed.timestamp() - age))
            _reset_risk_series_cache()
            got = _compute_risk_series(root, days=30, now=fixed)["summary"]["stale_books"]
            assert bool(got) is stale, age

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
        assert {x["name"]: x for x in g["layers"]}["LiquidityGate"]["rejections_24h"] == 1

    def test_a_naive_audit_timestamp_reads_as_utc(self, root: Path, monkeypatch):
        from sibyl.monitoring import portal_routes

        monkeypatch.setattr(portal_routes, "_try_pg", lambda: None)
        fixed = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC)
        _seed_risk_checks(
            root, [{"timestamp": "2026-10-09T21:00:00", "layer": "liquidity", "approved": False}]
        )
        g = portal_routes._read_risk_gates(root, now=fixed)
        liq = {x["name"]: x for x in g["layers"]}["LiquidityGate"]
        assert liq["rejections_24h"] == 1 and liq["filtering"] is True

    def test_the_live_hero_counts_only_latched_layers(self):
        text = (PAGES / "live.html").read_text()
        assert "if (l.latched) tripped++;" in text
        assert 'if (status === "tripped") tripped++;' not in text

    def test_a_latched_book_with_no_history_is_still_a_breach(self, root: Path):
        """The copy trader keeps no pnl_history, so it is absent from the curves; its
        own latch must still reach the hero."""
        _state(root, "copy_trader", {"initial_equity_cents": 500_000, "kill_switch_active": True})
        s = _series(root)
        absent = {a["strategy"]: a for a in s["absent"]}
        assert absent["copy_trader"]["envelope"] == "breach"
        assert s["summary"]["envelope_status"] == "breach"
        assert s["summary"]["breaching"] == ["copy_trader"]

    def test_the_risk_hero_is_gated_on_the_envelope_verdict(self):
        text = (PAGES / "risk.html").read_text()
        assert "    if (s && s.summary && s.summary.envelope_status) {" in text
        assert "      const env = s.summary.envelope_status;" in text
