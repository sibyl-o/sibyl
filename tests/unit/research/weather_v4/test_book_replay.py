"""The v4 order-book replay: YES-leg convention, validity, sequence gaps, drops, freshness,
the REST cross-check and the grid/probe driver. Rows are shaped like the recorder's parquet
rows (``book_recorder.ParquetSink`` columns)."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from sibyl.research.weather_v4 import book_replay as rp

T = "KXHIGHCHI-26OCT16-B71.5"
U = "KXHIGHCHI-26OCT16-B73.5"
S0 = 1_792_000_000 * rp.NS


def snap(ns: int, ticker: str, yes: list, no: list, sid: int = 1, seq: int = 1) -> dict:
    return {"recv_ns": ns, "kind": "ws", "type": "orderbook_snapshot", "sid": sid, "seq": seq,
            "ticker": ticker, "price_convention": "yes_leg",
            "levels": json.dumps({"yes": yes, "no": no})}  # fmt: skip


def delta(
    ns: int, ticker: str, side: str, price: str, qty: str, sid: int = 1, seq: int = 2
) -> dict:
    return {"recv_ns": ns, "kind": "ws", "type": "orderbook_delta", "sid": sid, "seq": seq,
            "ticker": ticker, "price_convention": "yes_leg", "side": side, "price": price,
            "qty": qty}  # fmt: skip


def test_fixed_is_exact_and_refuses_extra_precision() -> None:
    assert rp.fixed("0.2900") == 290_000
    assert rp.fixed("-54.00") == -54_000_000
    assert rp.fixed("3.86") == 3_860_000
    with pytest.raises(rp.ReplayError):
        rp.fixed("0.0000001")
    with pytest.raises(rp.ReplayError):
        rp.fixed("1e-3")


def test_yes_ask_is_the_lowest_no_side_yes_leg_price() -> None:
    # Under use_yes_price=true a NO-side level at p offers YES at p: the ask is the MIN.
    r = rp.Replay()
    r.feed(snap(S0, T, [["0.3000", "10.00"], ["0.3200", "5.00"]],
                [["0.3500", "7.00"], ["0.4000", "1.00"]]))  # fmt: skip
    top = r.top(T, S0)
    assert top is not None and (top.yes_bid, top.yes_ask) == (320_000, 350_000)


def test_deltas_move_the_top_and_removing_the_best_recomputes() -> None:
    r = rp.Replay()
    r.feed(snap(S0, T, [["0.3000", "10.00"]], [["0.3500", "7.00"]]))
    r.feed(delta(S0 + 1, T, "yes", "0.3100", "2.00", seq=2))
    r.feed(delta(S0 + 2, T, "no", "0.3400", "1.00", seq=3))
    assert (r.top(T, S0 + 2).yes_bid, r.top(T, S0 + 2).yes_ask) == (310_000, 340_000)  # type: ignore[union-attr]
    r.feed(delta(S0 + 3, T, "yes", "0.3100", "-2.00", seq=4))
    r.feed(delta(S0 + 4, T, "no", "0.3400", "-1.00", seq=5))
    assert (r.top(T, S0 + 4).yes_bid, r.top(T, S0 + 4).yes_ask) == (300_000, 350_000)  # type: ignore[union-attr]
    r.feed(delta(S0 + 5, T, "no", "0.3500", "-7.00", seq=6))
    assert r.top(T, S0 + 5).yes_ask is None  # type: ignore[union-attr]


def test_a_sequence_gap_invalidates_every_book_on_the_sid_until_its_snapshot() -> None:
    r = rp.Replay()
    r.feed(snap(S0, T, [["0.30", "1"]], [["0.35", "1"]], seq=1))
    r.feed(snap(S0 + 1, U, [["0.10", "1"]], [["0.15", "1"]], seq=2))
    r.feed(snap(S0 + 2, "KXHIGHNY-26OCT16-B60.5", [["0.5", "1"]], [["0.6", "1"]], sid=9, seq=1))
    r.feed(delta(S0 + 3, T, "yes", "0.31", "1", seq=4))  # seq 3 was missed
    assert r.top(T, S0 + 3) is None and r.top(U, S0 + 3) is None
    assert r.top("KXHIGHNY-26OCT16-B60.5", S0 + 3) is not None  # another sid is untouched
    r.feed(snap(S0 + 4, T, [["0.30", "1"]], [["0.36", "1"]], seq=5))
    assert r.top(T, S0 + 4) is not None and r.top(U, S0 + 4) is None
    assert r.stats["seq_gaps"] == 1


def test_an_ok_ack_on_the_sid_advances_the_sequence_and_is_not_a_gap() -> None:
    # The venue's per-sid seq counts every frame on the sid (a get_snapshot's ok included).
    r = rp.Replay()
    r.feed(snap(S0, T, [["0.30", "1"]], [["0.35", "1"]], seq=1))
    r.feed({"recv_ns": S0 + 1, "kind": "ws", "type": "ok", "sid": 1, "seq": 2})
    r.feed(delta(S0 + 2, T, "yes", "0.31", "1", seq=3))
    top = r.top(T, S0 + 2)
    assert top is not None and top.yes_bid == 310_000
    assert "seq_gaps" not in r.stats


def test_a_dropped_connection_or_restart_invalidates_every_book() -> None:
    for text in (b"WS dropped: TimeoutError", b"starting"):
        r = rp.Replay()
        r.feed(snap(S0, T, [["0.30", "1"]], [["0.35", "1"]]))
        r.feed({"recv_ns": S0 + 1, "kind": "event", "type": "event", "raw": text})
        assert r.top(T, S0 + 1) is None
    r = rp.Replay()  # a REST-only event does not touch the WebSocket books
    r.feed(snap(S0, T, [["0.30", "1"]], [["0.35", "1"]]))
    r.feed({"recv_ns": S0 + 1, "kind": "event", "type": "event", "raw": b"REST suspend (1)"})
    assert r.top(T, S0 + 1) is not None


def test_unsubscribed_invalidates_that_sid() -> None:
    r = rp.Replay()
    r.feed(snap(S0, T, [["0.30", "1"]], [["0.35", "1"]], sid=3))
    r.feed({"recv_ns": S0 + 1, "kind": "ws", "type": "unsubscribed", "sid": 3, "seq": 2})
    assert r.top(T, S0 + 1) is None


def test_a_quiet_connection_is_not_a_current_book() -> None:
    r = rp.Replay()
    r.feed(snap(S0, T, [["0.30", "1"]], [["0.35", "1"]]))
    assert r.top(T, S0 + 120 * rp.NS) is not None  # exactly 120 s: still current
    assert r.top(T, S0 + 120 * rp.NS + 1) is None


def test_a_delta_before_any_snapshot_is_ignored_not_guessed() -> None:
    r = rp.Replay()
    r.feed(delta(S0, T, "yes", "0.31", "1", seq=1))
    assert r.top(T, S0) is None and r.stats["deltas_without_valid_book"] == 1


def test_a_book_row_in_another_price_convention_is_refused() -> None:
    row = snap(S0, T, [], [])
    row["price_convention"] = "no_leg"
    with pytest.raises(rp.ReplayError):
        rp.Replay().feed(row)


def test_the_rest_qa_row_is_compared_in_its_own_leg_prices() -> None:
    r = rp.Replay()
    r.feed(snap(S0, T, [["0.3000", "1"]], [["0.3500", "1"]]))
    # REST: YES bid 0.30, NO bid 0.65 (no-leg) -> YES ask 1 - 0.65 = 0.35: a match.
    qa = {"recv_ns": S0 + 1, "kind": "qa", "type": "orderbook", "ticker": T,
          "price_convention": "rest_bids_no_leg",
          "levels": json.dumps({"yes": [["0.3000", "4"]], "no": [["0.6500", "2"]]})}  # fmt: skip
    r.feed(qa)
    qa2 = dict(qa, recv_ns=S0 + 2, levels=json.dumps({"yes": [["0.3000", "4"]],
                                                      "no": [["0.6600", "2"]]}))  # fmt: skip
    r.feed(qa2)
    assert r.stats["qa_match"] == 1 and r.stats["qa_mismatch_ask"] == 1


def test_run_samples_the_grid_inclusive_of_rows_at_the_instant_and_answers_probes() -> None:
    g = 300 * rp.NS
    rows = [
        snap(S0 - 10, T, [["0.30", "1"]], [["0.35", "1"]], seq=1),
        delta(S0, T, "yes", "0.32", "1", seq=2),  # AT the first grid instant: included
        delta(S0 + 1, T, "yes", "0.33", "1", seq=3),
        {"recv_ns": S0 + g - 5, "kind": "ws", "type": "trade", "sid": 2, "seq": 1},
    ]
    out = list(rp.run(rows, grid_s=300, start_ns=S0, end_ns=S0 + 2 * g,
                      probes=[("k1", T, S0 - 5), ("k2", T, S0 + 1), ("k3", U, S0 + 1)]))  # fmt: skip
    grid = [x for k, x in out if k == "grid"]
    assert [(t.at_ns, t.yes_bid) for t in grid] == [(S0, 320_000), (S0 + g, 330_000)]  # type: ignore[attr-defined]
    probes = {x[0]: x[1] for k, x in out if k == "probe"}  # type: ignore[index]
    assert probes["k1"].yes_bid == 300_000 and probes["k2"].yes_bid == 330_000  # type: ignore[union-attr]
    assert probes["k3"] is None
    assert out[-1][0] == "stats"


def test_the_module_is_self_contained_so_it_can_run_on_gmk() -> None:
    # wx20_book_extract.py ships this file's source to gmk, which does not carry the branch.
    tree = ast.parse(Path(rp.__file__).read_text(encoding="utf-8"))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
    assert "sibyl" not in mods
    assert mods <= {"__future__", "json", "re", "collections", "dataclasses", "pyarrow"}
