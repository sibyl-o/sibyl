"""Tests for the weekly fill-preset calibration report (protocol §6, measure-only).

Contract under test: classification mirrors the booking layer's rule,
unusable quotes are filtered not fabricated, below-sample classes record
null (never a fake number), the breach flag matches the pre-registered
[0.75x, 1.25x] band, rows are idempotent per week_ending, and the preset
is derived from the booking layer's own cost model (not re-hardcoded).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from write_fill_calibration import (  # noqa: E402 - path insert must precede
    BAND_HI,
    BAND_LO,
    MIN_QUOTES,
    build_report,
    classify_line,
    most_recent_friday,
    preset_half_spread_rel,
    run,
    usable_half_spread_rel,
    week_seed,
)


def _line(
    *,
    symbol: str = "SPY260821P00550000",
    bid: int | None = 100,
    ask: int | None = 106,
    legs: list[dict] | None = None,
) -> dict:
    return {
        "legs": legs if legs is not None else [{"symbol": symbol, "side": "buy", "qty": 1}],
        "bid_cents": bid,
        "ask_cents": ask,
    }


class TestClassification:
    def test_occ_symbol_is_option_class(self) -> None:
        assert classify_line(_line(symbol="AAPL260821P00315000")) == "spy_option"

    def test_plain_ticker_is_equity_class(self) -> None:
        assert classify_line(_line(symbol="NVDA")) == "us_equity"

    def test_multileg_skipped(self) -> None:
        line = _line(legs=[{"symbol": "A"}, {"symbol": "B"}])
        assert classify_line(line) is None

    def test_empty_legs_skipped(self) -> None:
        assert classify_line({"legs": []}) is None


class TestQuoteUsability:
    def test_valid_quote(self) -> None:
        # bid=100 ask=106 → mid=103, half-spread=3 → 3/103
        hs = usable_half_spread_rel(_line(bid=100, ask=106))
        assert hs is not None and abs(hs - 3 / 103) < 1e-12

    def test_null_quote_unusable(self) -> None:
        assert usable_half_spread_rel(_line(bid=None, ask=None)) is None

    def test_crossed_quote_unusable(self) -> None:
        assert usable_half_spread_rel(_line(bid=110, ask=100)) is None

    def test_zero_bid_unusable(self) -> None:
        assert usable_half_spread_rel(_line(bid=0, ask=10)) is None


class TestPresetDerivation:
    def test_spy_option_preset_tracks_cost_model(self) -> None:
        # 1.5% half-spread per side, derived not hardcoded.
        assert abs(preset_half_spread_rel("spy_option") - 0.015) < 1e-4

    def test_us_equity_preset_tracks_cost_model(self) -> None:
        assert abs(preset_half_spread_rel("us_equity") - 0.0001) < 2e-5


class TestReport:
    def test_empty_class_records_null(self) -> None:
        # Only n == 0 records null — §6 specifies NO minimum-sample floor.
        row = build_report([_line(symbol="NVDA")], week_ending="2026-07-10")
        entry = row["classes"]["spy_option"]  # no option lines in the corpus
        assert entry["n_quotes"] == 0
        assert entry["median_half_spread_rel"] is None
        assert entry["breach"] is None

    def test_single_quote_still_measured(self) -> None:
        # Protocol fidelity: even n=1 gets a median/ratio; n_quotes lets the
        # decision-look reader weigh it. No silent floor.
        assert MIN_QUOTES == 1
        row = build_report([_line(bid=100, ask=106)], week_ending="2026-07-10")
        entry = row["classes"]["spy_option"]
        assert entry["n_quotes"] == 1
        assert entry["median_half_spread_rel"] is not None
        assert entry["breach"] is not None

    def test_breach_flag_matches_band(self) -> None:
        # Half-spread ≈ 2.9% >> 1.5% preset → ratio ~1.94 → breach.
        lines = [_line(bid=100, ask=106) for _ in range(MIN_QUOTES)]
        row = build_report(lines, week_ending="2026-07-10")
        entry = row["classes"]["spy_option"]
        assert entry["ratio_observed_over_preset"] > BAND_HI
        assert entry["breach"] is True

    def test_within_band_no_breach(self) -> None:
        # Preset 1.5% of mid: bid=1000, ask=1030 → mid=1015, hs=15/1015≈1.478% → ratio≈0.985.
        lines = [_line(bid=1000, ask=1030) for _ in range(MIN_QUOTES)]
        row = build_report(lines, week_ending="2026-07-10")
        entry = row["classes"]["spy_option"]
        assert BAND_LO <= entry["ratio_observed_over_preset"] <= BAND_HI
        assert entry["breach"] is False

    def test_ci_is_deterministic_per_week(self) -> None:
        lines = [_line(bid=100 + i, ask=110 + i) for i in range(20)]
        a = build_report(lines, week_ending="2026-07-10")
        b = build_report(lines, week_ending="2026-07-10")
        assert a["classes"]["spy_option"]["ci95"] == b["classes"]["spy_option"]["ci95"]

    def test_ci_seed_varies_across_weeks(self) -> None:
        # Consecutive weeks must not share a resampling sequence (the §6
        # trigger is two CONSECUTIVE breaches — correlated CIs would bias it).
        assert week_seed("2026-07-10") != week_seed("2026-07-17")

    def test_week_anchor_is_most_recent_friday(self) -> None:
        from datetime import date

        assert most_recent_friday(date(2026, 7, 10)) == date(2026, 7, 10)  # a Friday
        assert most_recent_friday(date(2026, 7, 11)) == date(2026, 7, 10)  # Sat retry
        assert most_recent_friday(date(2026, 7, 16)) == date(2026, 7, 10)  # Thu pre-fire
        assert most_recent_friday(date(2026, 7, 17)) == date(2026, 7, 17)  # next Friday

    def test_empty_corpus_still_produces_row(self) -> None:
        row = build_report([], week_ending="2026-07-10")
        assert row["corpus_lines"] == 0
        assert row["classes"]["spy_option"]["n_quotes"] == 0
        assert row["measure_only"] is True


class TestRunIdempotency:
    def test_run_appends_then_noops(self, tmp_path) -> None:
        trade_log = tmp_path / "options_trades.jsonl"
        trade_log.write_text(json.dumps(_line()) + "\n")
        artifact = tmp_path / "fill_calibration.jsonl"

        first = run(trade_log_path=trade_log, artifact_path=artifact, week_ending="2026-07-10")
        assert first is not None
        assert len(artifact.read_text().splitlines()) == 1

        second = run(trade_log_path=trade_log, artifact_path=artifact, week_ending="2026-07-10")
        assert second is None  # idempotent per week_ending
        assert len(artifact.read_text().splitlines()) == 1

        third = run(trade_log_path=trade_log, artifact_path=artifact, week_ending="2026-07-17")
        assert third is not None
        assert len(artifact.read_text().splitlines()) == 2

    def test_missing_trade_log_records_empty_row(self, tmp_path) -> None:
        artifact = tmp_path / "fill_calibration.jsonl"
        row = run(
            trade_log_path=tmp_path / "nope.jsonl",
            artifact_path=artifact,
            week_ending="2026-07-10",
        )
        assert row is not None and row["corpus_lines"] == 0
