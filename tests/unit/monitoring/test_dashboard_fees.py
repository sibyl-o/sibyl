import json
from pathlib import Path

from sibyl.monitoring.ops_dashboard import DashboardDataReader


def test_read_paper_states_exposes_cumulative_fees(tmp_path: Path):
    state = {
        "initial_equity_cents": 1_000_000,
        "cash_cents": 1_726_177,
        "realized_pnl_cents": 770_265,
        "unrealized_pnl_cents": 12_650,
        "cumulative_fees_cents": 1_974_328,
        "trade_count": 10,
        "winning_trades": 2,
        "positions": {},
        "pnl_history": [],
    }
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "paper_crypto_state.json").write_text(json.dumps(state))
    reader = DashboardDataReader(tmp_path)
    rows = reader.read_paper_states()
    crypto = next(r for r in rows if r.get("domain") == "crypto")
    assert crypto["cumulative_fees_cents"] == 1_974_328
