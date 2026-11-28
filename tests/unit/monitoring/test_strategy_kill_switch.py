"""Tests for per-strategy kill-switch automation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.monitoring.recommendations import (
    RecommendationQueue,
    TradeRecommendation,
)
from sibyl.monitoring.strategy_kill_switch import (
    DEFAULT_TRIP_THRESHOLDS,
    _festina_live_dd,
    check_all,
    clear_halt,
    compute_window_dd,
    halt_file,
    is_halted,
)


def _patched_halt_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._halt_dir",
        lambda: tmp_path / "ks",
    )


def _rec(strategy: str, pnl_cents: int, offset_days: int, status: str = "filled"):
    r = TradeRecommendation.create(
        strategy=strategy,
        ticker="X",
        side="SELL_TO_OPEN",
        qty=1,
        est_price=1.0,
        reason="t",
        confidence=0.5,
        risk_cents=1000,
    )
    r.status = status
    r.realized_pnl_cents = pnl_cents
    ts = datetime.now(UTC) - timedelta(days=offset_days)
    r.updated_at = ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return r


class TestHaltFile:
    def test_write_creates_file(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        assert not is_halted("put_write")
        halt_file("put_write", "test reason")
        assert is_halted("put_write")

    def test_clear_removes_halt(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        halt_file("put_write", "t")
        assert clear_halt("put_write")
        assert not is_halted("put_write")

    def test_clear_when_not_halted_returns_false(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        assert not clear_halt("put_write")


class TestClearHaltAutoHaltPath:
    """clear_halt() must also flip paper_state kill_switch.triggered.

    Audit 2026-05-01: dashboard's "clear" button on auto-halts (kill_switch
    tripped in paper_state without a halt file) returned 200 + cleared=false.
    The halt file path was empty so clear_halt short-circuited. This suite
    pins the new dual-source behavior.
    """

    def _patch_paths(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch._halt_dir",
            lambda: tmp_path / "ks",
        )
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch._data_dir",
            lambda: tmp_path,
        )

    def _write_paper_state(self, tmp_path: Path, name: str, *, triggered: bool) -> Path:
        import json

        p = tmp_path / f"paper_{name}_state.json"
        p.write_text(
            json.dumps(
                {
                    "label": name.capitalize(),
                    "kill_switch": {
                        "triggered": triggered,
                        "peak_equity_cents": 1000000,
                        "current_equity_cents": 900000,
                    },
                    "kill_switch_active": triggered,
                }
            )
        )
        return p

    def test_clears_paper_state_when_no_halt_file(self, tmp_path, monkeypatch):
        self._patch_paths(tmp_path, monkeypatch)
        ps_path = self._write_paper_state(tmp_path, "economics", triggered=True)

        # Strategy named like the dashboard surface ("Economics", capitalized).
        assert clear_halt("Economics", reason="manual_test") is True

        import json

        state = json.loads(ps_path.read_text())
        assert state["kill_switch"]["triggered"] is False
        assert state["kill_switch_active"] is False
        assert state["kill_switch"]["cleared_reason"] == "manual_test"
        assert "cleared_at" in state["kill_switch"]

    def test_clears_both_halt_file_and_paper_state(self, tmp_path, monkeypatch):
        self._patch_paths(tmp_path, monkeypatch)
        # Halt file present.
        halt_file("paper_economics", "manual halt")
        # Paper state also tripped.
        ps_path = self._write_paper_state(tmp_path, "economics", triggered=True)

        assert clear_halt("paper_economics") is True
        # Halt file gone.
        assert not is_halted("paper_economics")
        # Paper state flipped.
        import json

        state = json.loads(ps_path.read_text())
        assert state["kill_switch"]["triggered"] is False

    def test_returns_false_when_neither_source_active(self, tmp_path, monkeypatch):
        self._patch_paths(tmp_path, monkeypatch)
        # Paper state present but not triggered.
        self._write_paper_state(tmp_path, "economics", triggered=False)
        assert clear_halt("Economics") is False

    def test_resolves_three_naming_forms(self, tmp_path, monkeypatch):
        """Dashboard surfaces strategy names as 'Economics' / 'paper_economics' / 'economics'.

        All three should resolve to data/paper_economics_state.json.
        """
        self._patch_paths(tmp_path, monkeypatch)
        for name in ("Economics", "paper_economics", "economics"):
            ps_path = self._write_paper_state(tmp_path, "economics", triggered=True)
            assert clear_halt(name) is True, f"name={name!r} failed to clear"
            import json

            assert json.loads(ps_path.read_text())["kill_switch"]["triggered"] is False

    def test_paper_state_write_is_atomic(self, tmp_path, monkeypatch):
        """Atomic rename ensures a concurrent reader never sees half-written state."""
        self._patch_paths(tmp_path, monkeypatch)
        ps_path = self._write_paper_state(tmp_path, "economics", triggered=True)
        assert clear_halt("Economics") is True
        # Tmp file should not linger.
        assert not (ps_path.with_suffix(".json.tmp")).exists()
        # Final file is well-formed JSON.
        import json

        json.loads(ps_path.read_text())


class TestWindowDD:
    def test_returns_zero_with_no_fills(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        dd, n = compute_window_dd("put_write", queue=q)
        assert dd == 0.0 and n == 0

    def test_computes_cumulative_dd(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        # Wins, then big loss → 15% DD on 100k bankroll (1.5M cents).
        for i, (pnl_c, days_ago) in enumerate(
            [
                (+500_000, 20),  # +$5k
                (+400_000, 15),  # +$4k
                (-1_500_000, 10),  # −$15k → peak was +$9k, trough −$6k, DD = $15k / $100k = 15%
            ]
        ):
            r = _rec("put_write", pnl_c, days_ago)
            r.request_id = f"x-{i}"
            q.append(r)
        dd, n = compute_window_dd("put_write", queue=q, bankroll_usd=100_000.0)
        assert n == 3
        assert dd == pytest.approx(0.15, abs=0.005)

    def test_ignores_fills_outside_window(self, tmp_path: Path):
        # queue.append() stamps updated_at to now, so bypass it and write
        # the JSONL line directly with a backdated updated_at.
        import json as _json

        queue_file = tmp_path / "recommendations.jsonl"
        old_ts = (datetime.now(UTC) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        row = {
            "request_id": "old-rec-1",
            "strategy": "put_write",
            "ticker": "X",
            "side": "SELL_TO_OPEN",
            "qty": 1,
            "est_price": 1.0,
            "est_notional_usd": 1.0,
            "reason": "t",
            "confidence": 0.5,
            "risk_cents": 1000,
            "kill_switches": [],
            "status": "filled",
            "created_at": old_ts,
            "updated_at": old_ts,
            "expires_at": old_ts,
            "notes": "",
            "broker_order_id": "",
            "fill_price": 0.0,
            "fill_qty": 0.0,
            "realized_pnl_cents": -5_000_000,
        }
        queue_file.write_text(_json.dumps(row) + "\n")
        q = RecommendationQueue(queue_dir=tmp_path)
        dd, n = compute_window_dd("put_write", queue=q, window_days=30)
        assert dd == 0.0 and n == 0


class TestCheckAll:
    @pytest.fixture(autouse=True)
    def _no_live_festina(self, monkeypatch, tmp_path):
        # check_all now branches on strategy=="festina" → _festina_live_dd(),
        # which on a box WITH the Public SDK + creds (the gmk/CI runner) would
        # make a REAL network call AND persist the production festina_live_hwm.json.
        # These tests target put_write/funding_harvest, so stub the festina branch
        # to None (skip) and redirect SIBYL_DATA_DIR to tmp — no test touches the
        # live broker or writes real money-path state.
        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch._festina_live_dd",
            lambda: None,
        )

    def test_trips_when_dd_exceeds_threshold(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        q = RecommendationQueue(queue_dir=tmp_path)
        # 15% DD on put_write (threshold 12%) → trip.
        for i, (pnl_c, days_ago) in enumerate(
            [
                (+200_000, 10),
                (-1_700_000, 5),  # DD ≈ 19% of $100k bankroll
            ]
        ):
            r = _rec("put_write", pnl_c, days_ago)
            r.request_id = f"p-{i}"
            q.append(r)
        statuses = check_all(queue=q, bankroll_usd=100_000.0)
        put_write = next(s for s in statuses if s.strategy == "put_write")
        assert put_write.halted is True
        assert is_halted("put_write")

    def test_does_not_trip_within_threshold(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        q = RecommendationQueue(queue_dir=tmp_path)
        # 5% DD on put_write (threshold 12%) → no trip.
        for i, (pnl_c, days_ago) in enumerate(
            [
                (+200_000, 10),
                (-500_000, 5),
            ]
        ):
            r = _rec("put_write", pnl_c, days_ago)
            r.request_id = f"p-{i}"
            q.append(r)
        statuses = check_all(queue=q, bankroll_usd=100_000.0)
        put_write = next(s for s in statuses if s.strategy == "put_write")
        assert put_write.halted is False
        assert not is_halted("put_write")


class TestHaltFileAtomicity:
    """Pin atomic-write behavior of halt_file (audit 2026-05-02 C4 / W2 HIGH).

    Asymmetric atomicity (clear_halt atomic, halt_file bare write_text)
    was the bug: a kill-switch toggle race or mid-write crash could leave
    a torn JSON file that an orchestrator reads as 'halted=True but
    unparseable' and silently fails halt enforcement.
    """

    def test_halt_file_uses_temp_then_rename(self, tmp_path: Path, monkeypatch):
        """Halt write should NOT leave a .tmp turd behind on success."""
        _patched_halt_dir(tmp_path, monkeypatch)
        halt_file("perf_strat", "perf trip")
        halt_dir = tmp_path / "ks"
        # The .halted target exists.
        assert (halt_dir / "perf_strat.halted").is_file()
        # No leftover .tmp file (rename is atomic + cleans up).
        leftovers = list(halt_dir.glob("*.tmp"))
        assert leftovers == [], f"unexpected leftover temp files: {leftovers}"

    def test_halt_file_payload_is_valid_json(self, tmp_path: Path, monkeypatch):
        """Whichever file the reader sees must parse cleanly — no torn writes."""
        import json as _json

        _patched_halt_dir(tmp_path, monkeypatch)
        halt_file("vrp", "test reason")
        payload = _json.loads((tmp_path / "ks" / "vrp.halted").read_text())
        assert payload["strategy"] == "vrp"
        assert payload["reason"] == "test reason"
        assert payload["cleared_at"] is None


class TestFestinaAutoTrip:
    """ADR-020 follow-up: festina gets a NAV-vs-HWM auto-trip (it does NOT fit the
    per-trade-rec compute_window_dd model, which was DEAD for festina)."""

    def _patch_dd(self, monkeypatch, value):
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch._festina_live_dd",
            lambda: value,
        )

    def test_threshold_is_above_execute_time_halt(self):
        # INVARIANT: the auto-latch must stay strictly above the execute-time
        # Item ② halt default so the OVERRIDABLE stop fires first and the operator
        # can de-risk before the unbypassable file-halt latches. Tie the assertion
        # to the gate's actual halt default (source of truth), not a copied literal,
        # so raising one without the other fails this test.
        from sibyl.risk.festina_gate import FestinaRiskGateConfig

        execute_halt_default = FestinaRiskGateConfig().halt_threshold_pct
        assert DEFAULT_TRIP_THRESHOLDS["festina"] > execute_halt_default

    def test_trips_when_live_dd_exceeds_threshold(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        self._patch_dd(monkeypatch, (0.25, 1))  # 25% > 20%
        statuses = check_all(queue=RecommendationQueue(queue_dir=tmp_path))
        festina = next(s for s in statuses if s.strategy == "festina")
        assert festina.halted is True
        assert is_halted("festina")
        assert "NAV vs HWM" in (festina.reason or "")

    def test_no_trip_below_threshold(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        self._patch_dd(monkeypatch, (0.10, 1))  # 10% < 20%
        statuses = check_all(queue=RecommendationQueue(queue_dir=tmp_path))
        festina = next(s for s in statuses if s.strategy == "festina")
        assert festina.halted is False
        assert not is_halted("festina")

    def test_skipped_when_live_nav_unavailable_does_not_crash(self, tmp_path, monkeypatch):
        # Fail-soft: a None (no creds / network / corrupt HWM) SKIPS festina and
        # must NOT crash the shared check that also serves put_write.
        _patched_halt_dir(tmp_path, monkeypatch)
        self._patch_dd(monkeypatch, None)
        statuses = check_all(queue=RecommendationQueue(queue_dir=tmp_path))
        festina = next(s for s in statuses if s.strategy == "festina")
        assert festina.halted is False
        assert not is_halted("festina")
        assert "unavailable" in (festina.reason or "")
        # put_write still processed (the shared loop didn't crash).
        assert any(s.strategy == "put_write" for s in statuses)

    def test_live_dd_helper_fails_soft_on_read_error(self, monkeypatch):
        # The pure-read sleeve NAV raising → _festina_live_dd returns None (skip).
        # No Public SDK / broker call — the auto-trip reads the durable checkpoint.
        def _boom(**k):
            raise RuntimeError("checkpoint corrupt")

        monkeypatch.setattr("sibyl.trading.festina.sleeve_nav.load_sleeve_nav_readonly", _boom)
        assert _festina_live_dd() is None

    def test_live_dd_helper_skips_when_sleeve_empty(self, monkeypatch):
        # Empty/absent sleeve → None (no trip), no broker call.
        monkeypatch.setattr(
            "sibyl.trading.festina.sleeve_nav.load_sleeve_nav_readonly", lambda **k: None
        )
        assert _festina_live_dd() is None

    def test_live_dd_helper_advances_hwm_on_success(self, tmp_path, monkeypatch):
        # A funded sleeve NAV $8k vs a seeded $10k HWM → 20% drawdown, folded
        # through the SAME live_hwm primitive. Sleeve NAV is injected (its
        # reconstruction is covered by test_sleeve_nav.py).
        from sibyl.trading.festina.sleeve_nav import SleeveNavResult

        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        (tmp_path / "festina_sleeve_hwm.json").write_text(
            '{"hwm_cents": 1000000, "nav_cents": 1000000, "basis": "sleeve"}'
        )
        monkeypatch.setattr(
            "sibyl.trading.festina.sleeve_nav.load_sleeve_nav_readonly",
            lambda **k: SleeveNavResult(
                nav_cents=800_000,
                is_empty=False,
                n_open_positions=1,
                realized_cents=0,
                unrealized_cents=-200_000,
            ),
        )
        result = _festina_live_dd()
        assert result is not None
        dd, n = result
        assert n == 1
        assert dd == pytest.approx(0.20)


class TestKillSwitchAlertRouting:
    """Sweep 2026-07-30: the trip alert POSTed raw to SLACK_WEBHOOK_URL —
    bypassing the pages channel, the operator mention, and the incident row —
    and returned silently when that env var was unset."""

    def test_trip_alert_routes_through_the_severity_router(self, monkeypatch):
        from unittest.mock import MagicMock

        import sibyl.monitoring.strategy_kill_switch as sks
        from sibyl.monitoring import webhooks as wh

        notifier = MagicMock()
        notifier.config.enabled = True
        notifier.notify_sync.return_value = True
        monkeypatch.setattr(wh.WebhookNotifier, "from_env", classmethod(lambda cls: notifier))
        # The legacy raw path keyed on this; it must be irrelevant now.
        monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)

        sks._post_slack_alert("festina", "drawdown breach")

        notifier.notify_sync.assert_called_once()
        args, kwargs = notifier.notify_sync.call_args
        assert args[0] == wh.EVENT_KILL_SWITCH
        assert kwargs["severity"] == "critical"
        assert "festina" in args[1]

    def test_undeliverable_trip_is_logged_loudly_not_silent(self, monkeypatch, caplog):
        import logging
        from unittest.mock import MagicMock

        import sibyl.monitoring.strategy_kill_switch as sks
        from sibyl.monitoring import webhooks as wh

        notifier = MagicMock()
        notifier.config.enabled = False
        monkeypatch.setattr(wh.WebhookNotifier, "from_env", classmethod(lambda cls: notifier))

        with caplog.at_level(logging.ERROR):
            sks._post_slack_alert("festina", "drawdown breach")

        notifier.notify_sync.assert_not_called()
        assert any("reached no one" in r.message for r in caplog.records)


class TestRuinLatchClear:
    """A ``ruin`` latch is cleared only with the operator's explicit acknowledgment
    (``sibyl kill-switches clear <book> --ruin``). Every other caller of ``clear_halt``
    (the dashboard, Slack, the stale-halt scrubber) is refused before any file moves."""

    def _patch_paths(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch._halt_dir", lambda: tmp_path / "ks"
        )
        monkeypatch.setattr("sibyl.monitoring.strategy_kill_switch._data_dir", lambda: tmp_path)

    def _write(self, tmp_path: Path, name: str, reason: str) -> Path:
        import json

        p = tmp_path / f"paper_{name}_state.json"
        # The MLB checkpoint's shape on gmk (2026-11-28), latched as the boot would.
        p.write_text(
            json.dumps(
                {
                    "kill_switch": {
                        "triggered": True,
                        "trigger_reason": reason,
                        "peak_equity_cents": 5,
                        "current_equity_cents": 5,
                        "day_start_equity_cents": 5,
                    },
                    "kill_switch_active": True,
                }
            )
        )
        return p

    def test_a_ruin_latch_is_refused_without_the_acknowledgment(self, tmp_path, monkeypatch):
        from sibyl.monitoring.strategy_kill_switch import RuinClearRefused

        self._patch_paths(tmp_path, monkeypatch)
        ps = self._write(tmp_path, "mlb", "ruin")
        halt_file("mlb", "manual halt")
        before = ps.read_bytes()
        with pytest.raises(RuinClearRefused, match="--ruin"):
            clear_halt("mlb", reason="dashboard")
        # Refused before ANY file moved: the checkpoint and the halt file are untouched.
        assert ps.read_bytes() == before
        assert is_halted("mlb")

    def test_a_ruin_trip_that_lands_mid_clear_is_refused_before_any_side_effect(
        self, tmp_path, monkeypatch
    ):
        """The race: the first check reads the book unlatched, then a running trader saves
        a ruin trip before the clear reads the checkpoint itself. The clear is refused, and
        nothing moved: not the checkpoint, and not the manual halt file either."""
        from sibyl.monitoring.strategy_kill_switch import RuinClearRefused

        self._patch_paths(tmp_path, monkeypatch)
        ps = self._write(tmp_path, "mlb", "ruin")
        halt_file("mlb", "manual halt")
        before = ps.read_bytes()
        # The first check sees the checkpoint as it stood before the trader's save.
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch._ruin_latched", lambda _path: False
        )
        with pytest.raises(RuinClearRefused, match="--ruin"):
            clear_halt("mlb", reason="dashboard")
        assert ps.read_bytes() == before
        assert is_halted("mlb")
        assert sorted(p.name for p in (tmp_path / "ks").iterdir()) == ["mlb.halted"]

    def test_the_acknowledgment_clears_it_and_says_so(self, tmp_path, monkeypatch, caplog):
        import json
        import logging

        self._patch_paths(tmp_path, monkeypatch)
        ps = self._write(tmp_path, "mlb", "ruin")
        caplog.set_level(logging.WARNING, logger="sibyl.monitoring.strategy_kill_switch")
        assert clear_halt("mlb", reason="recapitalized", acknowledge_ruin=True) is True
        ks = json.loads(ps.read_text())["kill_switch"]
        assert ks["triggered"] is False
        assert ks["cleared_reason"] == "recapitalized"
        assert any("RUIN latch cleared" in r.getMessage() for r in caplog.records)

    def test_any_other_trip_clears_as_before(self, tmp_path, monkeypatch):
        self._patch_paths(tmp_path, monkeypatch)
        self._write(tmp_path, "nhl", "daily_loss")
        assert clear_halt("nhl") is True

    def test_a_weather_book_is_refused_even_with_the_acknowledgment(self, tmp_path, monkeypatch):
        from sibyl.monitoring.strategy_kill_switch import WeatherClearRefused

        self._patch_paths(tmp_path, monkeypatch)
        ps = self._write(tmp_path, "weather_ensemble", "ruin")
        before = ps.read_bytes()
        with pytest.raises(WeatherClearRefused):
            clear_halt("weather_ensemble", acknowledge_ruin=True)
        assert ps.read_bytes() == before

    def test_the_cli_refuses_without_ruin_and_clears_with_it(self, tmp_path, monkeypatch):
        import json

        from typer.testing import CliRunner

        from sibyl.cli.kill_switch_cli import kill_switch_app

        self._patch_paths(tmp_path, monkeypatch)
        ps = self._write(tmp_path, "mlb", "ruin")
        runner = CliRunner()
        refused = runner.invoke(kill_switch_app, ["clear", "mlb"])
        assert refused.exit_code == 1
        assert "ruin" in refused.output
        assert json.loads(ps.read_text())["kill_switch"]["triggered"] is True
        ok = runner.invoke(kill_switch_app, ["clear", "mlb", "--ruin", "--reason", "recap"])
        assert ok.exit_code == 0, ok.output
        assert json.loads(ps.read_text())["kill_switch"]["triggered"] is False
