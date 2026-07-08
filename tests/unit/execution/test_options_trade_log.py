"""Round-trip tests for the shared options trade-log writer (+ Phase-5 W1-C NBBO fields)."""

import json

from sibyl.execution.options_trade_log import append_trade_log_entry
from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger, load_trade_log

_LEGS = [{"symbol": "SPY260821P00450000", "side": "sell", "qty": 2, "limit_price_cents": 185}]


def _append(path, **kw):
    append_trade_log_entry(
        path,
        request_id="r1",
        strategy="vrp_harvest",
        underlying="SPY",
        legs=_LEGS,
        status="filled",
        fill_price_cents=185,
        filled_quantity=2,
        order_id="o1",
        **kw,
    )


def test_quote_fields_default_null(tmp_path):
    p = tmp_path / "t.jsonl"
    _append(p)
    e = json.loads(p.read_text())
    assert e["bid_cents"] is None
    assert e["ask_cents"] is None
    assert e["quote_ts"] is None


def test_quote_fields_round_trip(tmp_path):
    p = tmp_path / "t.jsonl"
    _append(p, bid_cents=180, ask_cents=190, quote_ts="2026-07-08T15:30:00.000000Z")
    e = json.loads(p.read_text())
    assert e["bid_cents"] == 180
    assert e["ask_cents"] == 190
    assert e["quote_ts"] == "2026-07-08T15:30:00.000000Z"


def test_ledger_replay_tolerates_quote_fields(tmp_path):
    # The sleeve replay reads via dict.get and must IGNORE the new keys.
    p = tmp_path / "t.jsonl"
    _append(p, bid_cents=180, ask_cents=190, quote_ts="2026-07-08T15:30:00.000000Z")
    states = OptionsSleeveLedger().replay(load_trade_log(p))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}


def test_ledger_replay_tolerates_absent_quote_fields(tmp_path):
    # Pre-W1-C lines (no quote keys at all) keep replaying byte-identically.
    p = tmp_path / "t.jsonl"
    _append(p)
    entry = json.loads(p.read_text())
    for k in ("bid_cents", "ask_cents", "quote_ts"):
        entry.pop(k)
    p.write_text(json.dumps(entry) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(p))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}
