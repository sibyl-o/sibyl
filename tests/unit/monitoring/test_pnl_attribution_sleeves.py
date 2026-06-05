"""WS-FLY FLY-4: per-sleeve PnL attribution rollups."""

from __future__ import annotations

from sibyl.monitoring.pnl_attribution import PnLAttributor


def _attr_trade(a: PnLAttributor, cid: str, sleeve: str, *, t: float = 1_000_000.0) -> None:
    a.attribute_trade(
        contract_id=cid,
        side="buy",
        predicted_prob=0.60,
        market_price_cents=50,
        fill_price_cents=52,
        signal_time=t,
        fill_time=t + 1,
        mid_at_fill_cents=51,
        sleeve=sleeve,
    )


class TestSummarizeBySleeve:
    def test_groups_by_sleeve(self) -> None:
        a = PnLAttributor()
        _attr_trade(a, "ESM26", "futures")
        _attr_trade(a, "CLN26", "commodity")
        _attr_trade(a, "AAPL", "equities")
        a.add_settlement("ESM26", 8)
        a.add_settlement("CLN26", -3)

        out = a.summarize_by_sleeve()
        assert set(out) == {"futures", "commodity", "equities"}
        assert out["futures"][0].realized_pnl_total == 8
        assert out["commodity"][0].realized_pnl_total == -3
        # equities has no settlement → 0 realized, still surfaced as a sleeve.
        assert out["equities"][0].realized_pnl_total == 0
        assert out["equities"][0].trade_count == 1

    def test_untagged_trades_bucket_unattributed(self) -> None:
        a = PnLAttributor()
        _attr_trade(a, "X", "")  # no sleeve
        out = a.summarize_by_sleeve()
        assert set(out) == {"unattributed"}

    def test_settlement_deduped_per_contract_within_sleeve(self) -> None:
        # Two trades on the SAME contract+sleeve share one settlement outcome.
        a = PnLAttributor()
        _attr_trade(a, "ESM26", "futures")
        _attr_trade(a, "ESM26", "futures")
        a.add_settlement("ESM26", 10)
        out = a.summarize_by_sleeve()
        assert out["futures"][0].trade_count == 2
        assert out["futures"][0].realized_pnl_total == 10  # counted once

    def test_empty_attributor_returns_empty_dict(self) -> None:
        assert PnLAttributor().summarize_by_sleeve() == {}

    def test_daily_period_subgroups_each_sleeve(self) -> None:
        a = PnLAttributor()
        day1 = 1_700_000_000.0  # 2023-11-14
        day2 = day1 + 86_400.0
        _attr_trade(a, "ESM26", "futures", t=day1)
        _attr_trade(a, "ESU26", "futures", t=day2)
        out = a.summarize_by_sleeve(period="daily")
        assert len(out["futures"]) == 2  # two distinct UTC days
        assert {s.period for s in out["futures"]} == {"2023-11-14", "2023-11-15"}


class TestBackCompat:
    def test_load_artifact_without_sleeve_field(self, tmp_path) -> None:
        # Pre-FLY-4 artifacts have no `sleeve` key — must load with "".
        import json

        legacy = {
            "trades": [
                {
                    "contract_id": "OLD",
                    "side": "buy",
                    "gross_edge_cents": 10,
                    "execution_cost_cents": 1,
                    "timing_cost_cents": 1,
                    "net_edge_cents": 8,
                    "realized_pnl_cents": None,
                    "edge_captured_pct": None,
                    "signal_time": 1_000_000.0,
                    "fill_time": 1_000_001.0,
                }
            ],
            "settlements": {},
        }
        p = tmp_path / "pnl_attribution.json"
        p.write_text(json.dumps(legacy))
        a = PnLAttributor.load(p)
        assert a.summarize_by_sleeve() == {"unattributed": a.summarize_by_sleeve()["unattributed"]}
        assert a._trades[0].sleeve == ""

    def test_round_trip_preserves_sleeve(self, tmp_path) -> None:
        a = PnLAttributor()
        _attr_trade(a, "ESM26", "futures")
        p = tmp_path / "pnl_attribution.json"
        a.save(p)
        b = PnLAttributor.load(p)
        assert b._trades[0].sleeve == "futures"
        assert "futures" in b.summarize_by_sleeve()
