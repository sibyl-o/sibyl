"""Tests for UW scoring CLIs (insider, dark_pool, options_flow).

Focused on the primary-signal math, stub determinism, artifact shape,
and the CLI error paths. Live-mode tests use an async-mock fetcher.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from sibyl.cli import app as root_app
from sibyl.cli.score_uw_cli import (
    _dark_pool_primary,
    _insider_flow_primary,
    _options_flow_primary,
    _stub_scores,
)


def _universe(tmp_path: Path, tickers: list[str]) -> Path:
    path = tmp_path / "universe.txt"
    path.write_text("\n".join(tickers))
    return path


class TestPrimarySignalMath:
    def test_insider_net_flow(self):
        # ticker-flow premium is signed (buys +, sells -), so net = buy + sell.
        assert (
            _insider_flow_primary(
                {
                    "uw_insiderflow_buy_premium_total": 1000,
                    "uw_insiderflow_sell_premium_total": -300,
                }
            )
            == 700
        )
        assert (
            _insider_flow_primary(
                {
                    "uw_insiderflow_buy_premium_total": 100,
                    "uw_insiderflow_sell_premium_total": -500,
                }
            )
            == -400
        )

    def test_insider_missing_keys_zero(self):
        assert _insider_flow_primary({}) == 0.0

    def test_insider_nan_values_treated_as_zero(self):
        # compute_signals can emit NaN totals when a side has no rows.
        assert (
            _insider_flow_primary(
                {
                    "uw_insiderflow_buy_premium_total": float("nan"),
                    "uw_insiderflow_sell_premium_total": -300,
                }
            )
            == -300
        )

    def test_dark_pool_centered_on_half(self):
        # ratio 0.7 → +0.2 buy pressure; ratio 0.3 → -0.2 sell pressure.
        assert _dark_pool_primary({"dp_buy_volume_ratio": 0.7}) == pytest.approx(0.2)
        assert _dark_pool_primary({"dp_buy_volume_ratio": 0.3}) == pytest.approx(-0.2)

    def test_dark_pool_nan_returns_zero(self):
        assert _dark_pool_primary({"dp_buy_volume_ratio": float("nan")}) == 0.0
        assert _dark_pool_primary({}) == 0.0
        assert _dark_pool_primary({"dp_buy_volume_ratio": None}) == 0.0

    def test_options_flow_centered_on_one(self):
        # ratio 1.5 → +0.5 bullish; ratio 0.5 → -0.5 bearish.
        assert _options_flow_primary({"uw_flow_call_put_premium_ratio": 1.5}) == pytest.approx(0.5)
        assert _options_flow_primary({"uw_flow_call_put_premium_ratio": 0.5}) == pytest.approx(-0.5)

    def test_options_flow_nan_returns_zero(self):
        assert _options_flow_primary({"uw_flow_call_put_premium_ratio": float("nan")}) == 0.0


class TestStubScores:
    def test_stub_deterministic_per_source_ticker(self):
        # Same (source, ticker) should always produce the same score.
        a1 = _stub_scores("insider", ["AAPL", "MSFT"])
        a2 = _stub_scores("insider", ["AAPL", "MSFT"])
        assert a1 == a2

    def test_stub_different_sources_different_scores(self):
        # A given ticker's score differs across sources (not a bug if by
        # chance they collide, but overwhelmingly unlikely with different
        # seed material).
        s_insider = _stub_scores("insider", ["AAPL"])["AAPL"]
        s_dark = _stub_scores("dark_pool", ["AAPL"])["AAPL"]
        s_of = _stub_scores("options_flow", ["AAPL"])["AAPL"]
        assert s_insider != s_dark or s_insider != s_of

    def test_stub_scales_match_source_conventions(self):
        insider = _stub_scores("insider", ["AAPL", "MSFT", "GOOG", "XOM", "F"])
        dark = _stub_scores("dark_pool", ["AAPL", "MSFT", "GOOG", "XOM", "F"])
        opts = _stub_scores("options_flow", ["AAPL", "MSFT", "GOOG", "XOM", "F"])

        # Insider: dollar flows up to ~$5M.
        assert all(abs(v) <= 5_000_000 for v in insider.values())
        # Dark pool: ratio shift bounded by [-0.5, 0.5].
        assert all(abs(v) <= 0.5 for v in dark.values())
        # Options flow: ratio shift up to ~2.0.
        assert all(abs(v) <= 2.0 for v in opts.values())


class TestCliRunner:
    def test_insider_stub_writes_valid_artifact(self, tmp_path):
        universe = _universe(tmp_path, ["AAPL", "MSFT", "XOM"])
        out = tmp_path / "insider.json"
        runner = CliRunner()
        result = runner.invoke(
            root_app,
            [
                "score-uw-insider",
                "--universe",
                str(universe),
                "--out",
                str(out),
                "--stub",
            ],
        )
        assert result.exit_code == 0, result.output
        assert out.exists()
        payload = json.loads(out.read_text())
        assert payload["source"] == "insider"
        assert set(payload["scores"]) == {"AAPL", "MSFT", "XOM"}
        assert "as_of" in payload

    def test_dark_pool_stub_writes_valid_artifact(self, tmp_path):
        universe = _universe(tmp_path, ["AAPL"])
        out = tmp_path / "dp.json"
        runner = CliRunner()
        result = runner.invoke(
            root_app,
            ["score-uw-dark-pool", "--universe", str(universe), "--out", str(out), "--stub"],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(out.read_text())["source"] == "dark_pool"

    def test_options_flow_stub_writes_valid_artifact(self, tmp_path):
        universe = _universe(tmp_path, ["AAPL"])
        out = tmp_path / "of.json"
        runner = CliRunner()
        result = runner.invoke(
            root_app,
            [
                "score-uw-options-flow",
                "--universe",
                str(universe),
                "--out",
                str(out),
                "--stub",
            ],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(out.read_text())["source"] == "options_flow"

    def test_missing_universe_exits_2(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            root_app,
            [
                "score-uw-insider",
                "--universe",
                str(tmp_path / "nope.txt"),
                "--out",
                str(tmp_path / "x.json"),
                "--stub",
            ],
        )
        assert result.exit_code == 2
        assert "not found" in result.output.lower()

    def test_empty_universe_exits_2(self, tmp_path):
        universe = _universe(tmp_path, [])
        runner = CliRunner()
        result = runner.invoke(
            root_app,
            [
                "score-uw-insider",
                "--universe",
                str(universe),
                "--out",
                str(tmp_path / "x.json"),
                "--stub",
            ],
        )
        assert result.exit_code == 2
        assert "empty" in result.output.lower()


class TestLiveMode:
    def test_live_mode_uses_fetcher_and_primary_signal(self, tmp_path):
        universe = _universe(tmp_path, ["AAPL", "MSFT"])
        out = tmp_path / "insider.json"

        # Mock UWInsiderTickerFlowFetcher: fetch returns per-ticker flow rows,
        # compute_signals returns the ticker-flow signal dict. Sell premium is
        # signed negative (API convention), so net = buy + sell.
        fake_fetcher = AsyncMock()
        fake_fetcher.fetch = AsyncMock(
            side_effect=lambda t: [{"ticker": t, "amount": 1_000_000 if t == "AAPL" else 500_000}]
        )
        fake_fetcher_cls = type(
            "FakeInsiderFlowFetcher",
            (),
            {
                "__init__": lambda self: None,
                "fetch": fake_fetcher.fetch,
                "compute_signals": staticmethod(
                    lambda data: {
                        "uw_insiderflow_buy_premium_total": data[0]["amount"],
                        "uw_insiderflow_sell_premium_total": -200_000,
                    }
                ),
            },
        )

        runner = CliRunner()
        with patch(
            "sibyl.domains.equities.data.uw_insider_ticker_flow_fetcher.UWInsiderTickerFlowFetcher",
            fake_fetcher_cls,
        ):
            result = runner.invoke(
                root_app,
                [
                    "score-uw-insider",
                    "--universe",
                    str(universe),
                    "--out",
                    str(out),
                    "--live",
                ],
            )

        assert result.exit_code == 0, result.output
        payload = json.loads(out.read_text())
        # AAPL: 1M - 200K = 800K; MSFT: 500K - 200K = 300K.
        assert payload["scores"]["AAPL"] == pytest.approx(800_000)
        assert payload["scores"]["MSFT"] == pytest.approx(300_000)

    def test_live_mode_per_ticker_error_isolated(self, tmp_path):
        universe = _universe(tmp_path, ["AAPL", "MSFT"])
        out = tmp_path / "insider.json"

        async def _fetch(ticker: str) -> list[dict]:
            if ticker == "MSFT":
                raise RuntimeError("UW 503")
            return [{"amount": 1_000_000}]

        # AsyncMock wrapper so the class-attribute assignment doesn't
        # bind `self` (we want a bare function lookup from the instance).
        fetch_mock = AsyncMock(side_effect=_fetch)
        fake_cls = type(
            "FakeInsiderFlowFetcher",
            (),
            {
                "__init__": lambda self: None,
                "fetch": fetch_mock,
                "compute_signals": staticmethod(
                    lambda d: {
                        "uw_insiderflow_buy_premium_total": d[0]["amount"],
                        "uw_insiderflow_sell_premium_total": 0,
                    }
                ),
            },
        )

        runner = CliRunner()
        with patch(
            "sibyl.domains.equities.data.uw_insider_ticker_flow_fetcher.UWInsiderTickerFlowFetcher",
            fake_cls,
        ):
            result = runner.invoke(
                root_app,
                [
                    "score-uw-insider",
                    "--universe",
                    str(universe),
                    "--out",
                    str(out),
                    "--live",
                ],
            )

        assert result.exit_code == 0, result.output
        payload = json.loads(out.read_text())
        # AAPL succeeded; MSFT failed and was excluded from the artifact.
        assert "AAPL" in payload["scores"]
        assert "MSFT" not in payload["scores"]
        assert "errors=1" in result.output
