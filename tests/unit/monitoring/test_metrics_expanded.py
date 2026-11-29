"""Tests for the Phase A expansion of the Prometheus exposition.

Each new metric family is exercised against:
  * a "happy" fixture that populates the source file in tmp_path,
    asserting the metric appears in the registry with expected labels +
    value;
  * a "missing source" path, asserting no exception bubbles up and the
    family is either absent or zero-valued — never a 500.

The existing ``test_metrics_endpoint.py`` covers the original 8 metric
families; this module strictly covers the additions.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.monitoring import metrics as metrics_mod

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """A clean tmp project root with the directory shape the collectors expect."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "recommendations").mkdir()
    (tmp_path / "data" / "regime").mkdir()
    (tmp_path / "data" / "risk").mkdir()
    (tmp_path / "logs" / "trading").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def stub_reader():
    """A reader stub that returns no paper states (legacy gauge no-op)."""
    reader = MagicMock()
    reader.read_paper_states.return_value = []
    return reader


@pytest.fixture()
def book_reader(project_root: Path):
    """The real dashboard reader: since B1 the per-book families read the book
    table's states through it (one enumeration for every reader), so a test that
    writes a book file needs the reader that finds it. The files are LIVE books'
    (crypto's book is retired; NFL's config sets no checkpoint)."""
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    return DashboardDataReader(project_root, cache_ttl_s=0.0)


def _render(reader, project_root: Path) -> str:
    body, _ = metrics_mod.render_metrics(reader, project_root)
    return body.decode("utf-8")


def _line_for(body: str, name: str) -> str | None:
    """Return the first non-comment line containing ``name`` (or None)."""
    for raw in body.splitlines():
        if raw.startswith("#"):
            continue
        if name in raw:
            return raw
    return None


# ---------------------------------------------------------------------------
# Family declarations always present (HELP/TYPE)
# ---------------------------------------------------------------------------


class TestFamiliesDeclared:
    """Even without data, every Phase A family must declare HELP/TYPE."""

    def test_all_new_families_declared(self, stub_reader, project_root: Path):
        body = _render(stub_reader, project_root)
        expected = [
            "sibyl_realized_pnl_usd_total",
            "sibyl_drawdown_pct",
            "sibyl_drawdown_usd",
            "sibyl_open_positions_count",
            "sibyl_gross_exposure_usd",
            "sibyl_fill_latency_seconds",
            "sibyl_model_calibration_ece",
            "sibyl_regime_state",
            "sibyl_timer_last_run_status",
            "sibyl_recommendation_queue_depth",
            "sibyl_audit_trail_event_total",
        ]
        for name in expected:
            assert f"# HELP {name}" in body or f"# HELP {name}_total" in body, (
                f"missing HELP for {name}"
            )

    def test_no_exception_on_empty_project(self, stub_reader, project_root: Path):
        # Should not raise.
        body, content_type = metrics_mod.render_metrics(stub_reader, project_root)
        assert body
        assert content_type.startswith("text/plain")


# ---------------------------------------------------------------------------
# PnL family
# ---------------------------------------------------------------------------


class TestPnLFamily:
    def test_drawdown_from_pnl_history(self, book_reader, project_root: Path):
        # peak = 110_000, current = 95_000 → drawdown = 15_000 cents = $150,
        # pct = 15_000/110_000 ≈ 0.1363636
        state = {
            "realized_pnl_cents": 5_000,
            "positions": {},
            "pnl_history": [
                {"ts": "2026-04-01", "equity_cents": 100_000},
                {"ts": "2026-04-02", "equity_cents": 110_000},
                {"ts": "2026-04-03", "equity_cents": 95_000},
            ],
        }
        (project_root / "data" / "paper_economics_state.json").write_text(json.dumps(state))
        body = _render(book_reader, project_root)
        # drawdown_usd is exactly 150
        assert 'sibyl_drawdown_usd{strategy="economics"} 150' in body
        line = _line_for(body, 'sibyl_drawdown_pct{strategy="economics"}')
        assert line is not None
        # parse trailing number; expect ~0.1363636
        val = float(line.rsplit(" ", 1)[-1])
        assert 0.13 < val < 0.14

    def test_realized_pnl_counter_emitted_on_positive(self, book_reader, project_root: Path):
        state = {
            "realized_pnl_cents": 7_500,  # = $75
            "positions": {},
            "pnl_history": [],
        }
        (project_root / "data" / "paper_futures_state.json").write_text(json.dumps(state))
        body = _render(book_reader, project_root)
        # Counter exposition uses the _total suffix in the sample line.
        line = _line_for(body, 'sibyl_realized_pnl_usd_total{strategy="futures"}')
        assert line is not None
        assert "75" in line.split(" ")[-1]

    def test_drawdown_zero_when_history_empty(self, book_reader, project_root: Path):
        state = {"positions": {}, "pnl_history": []}
        (project_root / "data" / "paper_economics_state.json").write_text(json.dumps(state))
        body = _render(book_reader, project_root)
        # Either the family is declared without a sample, or the sample is 0.
        line = _line_for(body, 'sibyl_drawdown_usd{strategy="economics"}')
        if line is not None:
            assert line.endswith(" 0.0") or line.endswith(" 0")


# ---------------------------------------------------------------------------
# Open positions / exposure
# ---------------------------------------------------------------------------


class TestOpenPositions:
    def test_per_domain_counts_and_exposure(self, book_reader, project_root: Path):
        state = {
            "positions": {
                "CID-A": {"quantity": 100, "avg_price_cents": 50},
                "CID-B": {"quantity": 25, "avg_price_cents": 80},
                "CID-EMPTY": {"quantity": 0, "avg_price_cents": 50},  # skipped
            },
            "pnl_history": [],
        }
        (project_root / "data" / "paper_economics_state.json").write_text(json.dumps(state))
        body = _render(book_reader, project_root)
        assert 'sibyl_open_positions_count{book="economics",domain="economics"} 2' in body
        # 100*50 + 25*80 = 5000 + 2000 = 7000 cents → $70
        line = _line_for(body, 'sibyl_gross_exposure_usd{book="economics",domain="economics"}')
        assert line is not None
        assert line.endswith(" 70.0") or line.endswith(" 70")

    def test_missing_paper_state_omits_metric(self, book_reader, project_root: Path):
        body = _render(book_reader, project_root)
        # No paper state → no domain-labeled samples.
        assert 'sibyl_open_positions_count{book="economics",domain="economics"}' not in body


class TestAccountNav:
    # NAV uses the canonical equity figure, NOT cash + unrealized + realized
    # (audit 2026-05-30 HIGH-1). equity_cents wins when present; otherwise
    # initial_equity_cents + realized + unrealized. Cash is irrelevant.
    def test_nav_prefers_persisted_equity(self, book_reader, project_root: Path):
        # equity_cents present → used directly; 101000 cents → $1010.00.
        # The cash form would have read 96000 → $960 (understated by the
        # 5000c cost basis of the open position): proves they diverge.
        state = {
            "equity_cents": 101000,
            "cash_cents": 95000,
            "unrealized_pnl_cents": 1000,
            "realized_pnl_cents": 0,
            "positions": {"AAPL": {"quantity": 1}},
        }
        (project_root / "data" / "paper_economics_state.json").write_text(json.dumps(state))
        body = _render(book_reader, project_root)
        line = _line_for(body, 'sibyl_account_nav_usd{book="economics",domain="economics"}')
        assert line is not None
        assert line.endswith(" 1010.0") or line.endswith(" 1010")

    def test_nav_falls_back_to_initial_plus_pnl(self, book_reader, project_root: Path):
        # equity_cents absent → initial + realized + unrealized.
        # 100000 + 1500 - 200 = 101300 cents → $1013.00 (cash ignored).
        state = {
            "initial_equity_cents": 100000,
            "cash_cents": 50000,
            "unrealized_pnl_cents": 1500,
            "realized_pnl_cents": -200,
            "positions": {},
        }
        (project_root / "data" / "paper_economics_state.json").write_text(json.dumps(state))
        body = _render(book_reader, project_root)
        line = _line_for(body, 'sibyl_account_nav_usd{book="economics",domain="economics"}')
        assert line is not None
        assert line.endswith(" 1013.0") or line.endswith(" 1013")

    def test_missing_state_omits(self, book_reader, project_root: Path):
        body = _render(book_reader, project_root)
        assert 'sibyl_account_nav_usd{book="economics",domain="economics"}' not in body

    def test_missing_fields_default_zero(self, book_reader, project_root: Path):
        # Only cash present, no equity/initial/pnl → NAV = $0 (cash excluded).
        (project_root / "data" / "paper_futures_state.json").write_text(
            json.dumps({"cash_cents": 20000})
        )
        body = _render(book_reader, project_root)
        line = _line_for(body, 'sibyl_account_nav_usd{book="futures",domain="futures"}')
        assert line is not None
        assert line.endswith(" 0.0") or line.endswith(" 0")


# ---------------------------------------------------------------------------
# Slippage decomposition
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Model calibration ECE (renamed from PSI 2026-05-01 — underlying audit
# files emit ECE/Brier, not PSI)
# ---------------------------------------------------------------------------


class TestCalibrationECE:
    def test_ece_per_model(self, stub_reader, project_root: Path):
        # Mirrors the on-disk shape produced by CalibrationAuditResult.save():
        # models/<model_id>/calibration_audit.json with top-level `ece`.
        for mid, ece in [("crypto_v16b", 0.07), ("equities_v7", 0.21)]:
            audit_dir = project_root / "models" / mid
            audit_dir.mkdir(parents=True, exist_ok=True)
            (audit_dir / "calibration_audit.json").write_text(
                json.dumps({"domain": mid, "n_total": 100, "ece": ece, "brier": {}})
            )
        body = _render(stub_reader, project_root)
        line_crypto = _line_for(body, 'sibyl_model_calibration_ece{model="crypto_v16b"}')
        assert line_crypto is not None
        assert "0.07" in line_crypto
        line_eq = _line_for(body, 'sibyl_model_calibration_ece{model="equities_v7"}')
        assert line_eq is not None
        assert "0.21" in line_eq

    def test_missing_ece_field_skipped(self, stub_reader, project_root: Path):
        audit_dir = project_root / "models" / "weird_model"
        audit_dir.mkdir(parents=True, exist_ok=True)
        (audit_dir / "calibration_audit.json").write_text(json.dumps({"domain": "weird_model"}))
        body = _render(stub_reader, project_root)
        assert 'sibyl_model_calibration_ece{model="weird_model"}' not in body

    def test_no_files_no_samples(self, stub_reader, project_root: Path):
        body = _render(stub_reader, project_root)
        assert "sibyl_model_calibration_ece{model=" not in body


# ---------------------------------------------------------------------------
# Regime state
# ---------------------------------------------------------------------------


class TestRegimeState:
    def test_dimensions_emitted(self, stub_reader, project_root: Path):
        # Producer schema: flat global dict where keys are regime dimensions.
        # Recorder emits one series per int-valued dimension; nulls and
        # non-int probability fields are skipped.
        payload = {
            "hmm_regime": 1,
            "vol_regime": 2,
            "hurst_regime": 1,
            "macro_regime": None,
            "hmm_bull_prob": 0.42,  # float prob — should be skipped
            "_updated_at": "2026-05-01T00:30:02Z",  # non-numeric — skipped
        }
        (project_root / "data" / "regime" / "state.json").write_text(json.dumps(payload))
        body = _render(stub_reader, project_root)
        assert 'sibyl_regime_state{dimension="hmm_regime"} 1' in body
        assert 'sibyl_regime_state{dimension="vol_regime"} 2' in body
        assert 'sibyl_regime_state{dimension="hurst_regime"} 1' in body
        # null + float prob + non-listed dimension are silently skipped.
        assert 'dimension="macro_regime"' not in body
        assert 'dimension="hmm_bull_prob"' not in body
        assert 'dimension="_updated_at"' not in body

    def test_unknown_dimension_skipped(self, stub_reader, project_root: Path):
        payload = {"some_made_up_axis": 1}
        (project_root / "data" / "regime" / "state.json").write_text(json.dumps(payload))
        body = _render(stub_reader, project_root)
        # Not in _REGIME_INT_DIMENSIONS allow-list.
        assert 'sibyl_regime_state{dimension="some_made_up_axis"}' not in body

    def test_missing_file_no_crash(self, stub_reader, project_root: Path):
        body = _render(stub_reader, project_root)
        assert "sibyl_regime_state{dimension=" not in body


# ---------------------------------------------------------------------------
# Recommendation queue depth
# ---------------------------------------------------------------------------


class TestRecommendationQueue:
    def test_pending_per_strategy(self, stub_reader, project_root: Path):
        # Recorder reads recommendations.jsonl (the actual queue file
        # produced by RecommendationQueue.append) and reduces to current
        # state per request_id. Latest snapshot wins.
        path = project_root / "data" / "recommendations" / "recommendations.jsonl"
        path.write_text(
            "\n".join(
                [
                    json.dumps({"request_id": "A", "strategy": "momo_v3", "status": "pending"}),
                    json.dumps({"request_id": "B", "strategy": "momo_v3", "status": "pending"}),
                    json.dumps({"request_id": "C", "strategy": "value_v1", "status": "pending"}),
                    # Status transition: A → filled. Latest snapshot wins,
                    # so A no longer counts as pending.
                    json.dumps({"request_id": "A", "strategy": "momo_v3", "status": "filled"}),
                ]
            )
        )
        body = _render(stub_reader, project_root)
        # momo_v3: A filled, B pending → 1
        assert 'sibyl_recommendation_queue_depth{strategy="momo_v3"} 1' in body
        # value_v1: C pending → 1
        assert 'sibyl_recommendation_queue_depth{strategy="value_v1"} 1' in body

    def test_no_pending_no_samples(self, stub_reader, project_root: Path):
        path = project_root / "data" / "recommendations" / "recommendations.jsonl"
        path.write_text(json.dumps({"request_id": "Z", "strategy": "x", "status": "filled"}))
        body = _render(stub_reader, project_root)
        assert "sibyl_recommendation_queue_depth{strategy=" not in body

    def test_no_file_no_samples(self, stub_reader, project_root: Path):
        body = _render(stub_reader, project_root)
        assert "sibyl_recommendation_queue_depth{strategy=" not in body


# ---------------------------------------------------------------------------
# Audit trail event totals
# ---------------------------------------------------------------------------


class TestAuditEvents:
    def test_event_counts_by_type(self, stub_reader, project_root: Path):
        path = project_root / "data" / "audit_trail.jsonl"
        path.write_text(
            "\n".join(
                [
                    json.dumps({"event_type": "kill_switch", "ts": "..."}),
                    json.dumps({"event_type": "kill_switch", "ts": "..."}),
                    json.dumps({"event_type": "order_fill", "ts": "..."}),
                    json.dumps({"event_type": "operator_override", "ts": "..."}),
                ]
            )
        )
        body = _render(stub_reader, project_root)
        # Counter exposition writes _total suffix.
        line_kill = _line_for(body, 'sibyl_audit_trail_event_total{event_type="kill_switch"}')
        assert line_kill is not None
        assert line_kill.endswith(" 2.0") or line_kill.endswith(" 2")
        line_fill = _line_for(body, 'sibyl_audit_trail_event_total{event_type="order_fill"}')
        assert line_fill is not None
        assert line_fill.endswith(" 1.0") or line_fill.endswith(" 1")

    def test_no_file_no_samples(self, stub_reader, project_root: Path):
        body = _render(stub_reader, project_root)
        assert "sibyl_audit_trail_event_total{" not in body


# ---------------------------------------------------------------------------
# Fill latency histogram
# ---------------------------------------------------------------------------


class TestFillLatency:
    def test_buckets_increase_monotonically(self, stub_reader, project_root: Path):
        # 5 fills each at 0.2s → all fall into the 0.5/1/5/10 buckets.
        path = project_root / "logs" / "trading" / "trades.jsonl"
        rows = [
            {
                "submitted_ts": "2026-04-24T12:00:00+00:00",
                "filled_ts": "2026-04-24T12:00:00.200000+00:00",
            }
            for _ in range(5)
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows))
        body = _render(stub_reader, project_root)
        # All five observations land in the 0.5s bucket.
        line = _line_for(body, 'sibyl_fill_latency_seconds_bucket{le="0.5"}')
        assert line is not None
        # 5.0 (counts are floats).
        assert line.endswith(" 5.0") or line.endswith(" 5")
        # The 0.1s bucket is below the 0.2 observation → must be 0.
        line_low = _line_for(body, 'sibyl_fill_latency_seconds_bucket{le="0.1"}')
        assert line_low is not None
        assert line_low.endswith(" 0.0") or line_low.endswith(" 0")
        # +Inf is total count.
        line_inf = _line_for(body, 'sibyl_fill_latency_seconds_bucket{le="+Inf"}')
        assert line_inf is not None
        assert line_inf.endswith(" 5.0") or line_inf.endswith(" 5")

    def test_zero_observations_when_file_missing(self, stub_reader, project_root: Path):
        body = _render(stub_reader, project_root)
        # Histogram family is always declared. With no input the count is 0.
        line_inf = _line_for(body, 'sibyl_fill_latency_seconds_bucket{le="+Inf"}')
        assert line_inf is not None
        assert line_inf.endswith(" 0.0") or line_inf.endswith(" 0")

    def test_numeric_latency_field_fallback(self, stub_reader, project_root: Path):
        """When ``submitted_ts``/``filled_ts`` aren't present we fall back to
        the precomputed ``fill_latency_seconds`` field.
        """
        path = project_root / "logs" / "trading" / "trades.jsonl"
        path.write_text(json.dumps({"fill_latency_seconds": 0.03}) + "\n")
        body = _render(stub_reader, project_root)
        # 0.03 < 0.05 bucket → all "le >= 0.05" buckets are 1.
        line = _line_for(body, 'sibyl_fill_latency_seconds_bucket{le="0.05"}')
        assert line is not None
        assert line.endswith(" 1.0") or line.endswith(" 1")


# ---------------------------------------------------------------------------
# Timer status
# ---------------------------------------------------------------------------


class TestTimerStatus:
    def test_no_config_and_no_systemd_dir_no_metric(self, stub_reader, project_root: Path):
        # No config file AND no deploy/systemd glob → no series.
        body = _render(stub_reader, project_root)
        assert "sibyl_timer_last_run_status{unit=" not in body

    def test_systemd_glob_fallback(self, stub_reader, project_root: Path, monkeypatch):
        # No explicit config — populate deploy/systemd/sibyl-*.timer and
        # verify the recorder discovers them and emits one series each.
        sysd = project_root / "deploy" / "systemd"
        sysd.mkdir(parents=True, exist_ok=True)
        for name in ("sibyl-foo.timer", "sibyl-bar.timer"):
            (sysd / name).write_text("[Unit]\nDescription=test\n")

        class _Proc:
            stdout = "Result=success\nExecMainStatus=0\n"
            stderr = ""

        monkeypatch.setattr(metrics_mod.subprocess, "run", lambda *_a, **_kw: _Proc())
        body = _render(stub_reader, project_root)
        # The recorder converts X.timer → X.service for systemctl show.
        assert 'sibyl_timer_last_run_status{unit="sibyl-foo.service"} 0' in body
        assert 'sibyl_timer_last_run_status{unit="sibyl-bar.service"} 0' in body

    def test_systemctl_failure_silent(self, stub_reader, project_root: Path, monkeypatch):
        # Configure a unit; force the systemctl call to raise.
        cfg = project_root / "data" / "monitored_units.json"
        cfg.write_text(json.dumps({"units": ["sibyl-fake.timer"]}))

        def _boom(*_a, **_kw):
            raise FileNotFoundError("systemctl not on PATH")

        monkeypatch.setattr(metrics_mod.subprocess, "run", _boom)
        body = _render(stub_reader, project_root)
        # No sample emitted, no exception.
        assert "sibyl_timer_last_run_status{unit=" not in body

    def test_zero_exit_recorded_as_ok(self, stub_reader, project_root: Path, monkeypatch):
        cfg = project_root / "data" / "monitored_units.json"
        cfg.write_text(json.dumps({"units": ["sibyl-good.timer"]}))

        class _Proc:
            stdout = "Result=success\nExecMainStatus=0\n"
            stderr = ""

        monkeypatch.setattr(metrics_mod.subprocess, "run", lambda *_a, **_kw: _Proc())
        body = _render(stub_reader, project_root)
        assert 'sibyl_timer_last_run_status{unit="sibyl-good.timer"} 0' in body

    def test_nonzero_exit_recorded_as_failed(self, stub_reader, project_root: Path, monkeypatch):
        cfg = project_root / "data" / "monitored_units.json"
        cfg.write_text(json.dumps({"units": ["sibyl-bad.timer"]}))

        class _Proc:
            stdout = "Result=exit-code\nExecMainStatus=203\n"
            stderr = ""

        monkeypatch.setattr(metrics_mod.subprocess, "run", lambda *_a, **_kw: _Proc())
        body = _render(stub_reader, project_root)
        assert 'sibyl_timer_last_run_status{unit="sibyl-bad.timer"} 1' in body


# ---------------------------------------------------------------------------
# Drawdown helper unit test (exercises the pure function directly)
# ---------------------------------------------------------------------------


class TestDrawdownHelper:
    def test_drawdown_from_pnl_history(self):
        history = [
            {"equity_cents": 100_000},
            {"equity_cents": 120_000},
            {"equity_cents": 90_000},
        ]
        pct, usd = metrics_mod._drawdown_from_pnl_history(history)
        assert usd == pytest.approx(300.0)  # (120k-90k)/100
        assert pct == pytest.approx((120_000 - 90_000) / 120_000)

    def test_empty_history_returns_zero(self):
        pct, usd = metrics_mod._drawdown_from_pnl_history([])
        assert (pct, usd) == (0.0, 0.0)

    def test_recovered_history_returns_zero_drawdown(self):
        # Equity makes a new high — no current drawdown.
        history = [
            {"equity_cents": 100_000},
            {"equity_cents": 90_000},
            {"equity_cents": 110_000},
        ]
        pct, usd = metrics_mod._drawdown_from_pnl_history(history)
        assert (pct, usd) == (0.0, 0.0)


class TestTimerStatusBlessedExit:
    """A blessed detection must not read as a failed run.

    B-1 gives research units ``SuccessExitStatus=42`` so a completed-and-detected
    run stops being rendered as a crash. Measured on gmk (systemd 257.13), that
    leaves ``Result=success`` while ``ExecMainStatus`` *keeps* the 42 — so a
    collector that judges health on the exit integer alone re-creates exactly the
    false alarm B-1 exists to remove, one surface over.
    """

    def test_blessed_detection_is_ok(self, stub_reader, project_root: Path, monkeypatch):
        cfg = project_root / "data" / "monitored_units.json"
        cfg.write_text(json.dumps({"units": ["sibyl-research.timer"]}))

        class _Proc:
            stdout = "Result=success\nExecMainStatus=42\n"
            stderr = ""

        monkeypatch.setattr(metrics_mod.subprocess, "run", lambda *_a, **_kw: _Proc())
        body = _render(stub_reader, project_root)
        assert 'sibyl_timer_last_run_status{unit="sibyl-research.timer"} 0' in body

    def test_genuine_failure_still_flagged(self, stub_reader, project_root: Path, monkeypatch):
        # The null: blessing must not blind the gauge to a real crash.
        cfg = project_root / "data" / "monitored_units.json"
        cfg.write_text(json.dumps({"units": ["sibyl-broken.timer"]}))

        class _Proc:
            stdout = "Result=exit-code\nExecMainStatus=1\n"
            stderr = ""

        monkeypatch.setattr(metrics_mod.subprocess, "run", lambda *_a, **_kw: _Proc())
        body = _render(stub_reader, project_root)
        assert 'sibyl_timer_last_run_status{unit="sibyl-broken.timer"} 1' in body
