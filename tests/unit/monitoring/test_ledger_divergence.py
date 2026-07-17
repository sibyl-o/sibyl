"""Observe-only client↔tracker position-divergence tripwire (issue #1268 item 3)."""

from __future__ import annotations

from dataclasses import dataclass

from sibyl.monitoring.ledger_divergence import (
    MISSING_IN_CLIENT,
    MISSING_IN_TRACKER,
    QUANTITY_MISMATCH,
    SIDE_MISMATCH,
    compute_position_divergences,
    summarize_divergences,
)


@dataclass
class _Pos:
    contract_id: str
    side: str
    quantity: int


@dataclass
class _State:
    side: str
    quantity: int


def _client(*rows):
    return [_Pos(cid, side, qty) for cid, side, qty in rows]


def _tracker(*rows):
    return {cid: _State(side, qty) for cid, side, qty in rows}


def test_agreement_yields_no_divergence():
    client = _client(("KXBTC-A", "yes", 100), ("KXBTC-B", "no", 50))
    tracker = _tracker(("KXBTC-A", "yes", 100), ("KXBTC-B", "no", 50))
    assert compute_position_divergences(client, tracker) == []


def test_missing_in_tracker_is_the_1267_flip_class():
    # client holds a sweep-filled position the tracker never saw
    client = _client(("KXBTC-A", "yes", 100))
    tracker = _tracker()
    div = compute_position_divergences(client, tracker)
    assert len(div) == 1
    assert div[0].reason == MISSING_IN_TRACKER
    assert div[0].client_quantity == 100 and div[0].tracker_quantity == 0


def test_missing_in_client():
    client = _client()
    tracker = _tracker(("KXBTC-A", "no", 40))
    div = compute_position_divergences(client, tracker)
    assert len(div) == 1 and div[0].reason == MISSING_IN_CLIENT
    assert div[0].tracker_side == "no" and div[0].client_side is None


def test_quantity_mismatch():
    div = compute_position_divergences(
        _client(("KXBTC-A", "yes", 315)), _tracker(("KXBTC-A", "yes", 201))
    )
    assert len(div) == 1 and div[0].reason == QUANTITY_MISMATCH
    assert div[0].client_quantity == 315 and div[0].tracker_quantity == 201


def test_side_mismatch_is_a_flip():
    div = compute_position_divergences(
        _client(("KXBTC-A", "yes", 100)), _tracker(("KXBTC-A", "no", 100))
    )
    assert len(div) == 1 and div[0].reason == SIDE_MISMATCH


def test_closed_positions_are_not_divergences():
    # a zero-qty position on either side is closed, not a divergence
    client = _client(("KXBTC-A", "yes", 0))
    tracker = _tracker(("KXBTC-B", "no", 0))
    assert compute_position_divergences(client, tracker) == []


def test_side_normalized_across_enum_and_string():
    # a Side-enum-like object (has .value) compares equal to its string form
    class _SideEnum:
        def __init__(self, v):
            self.value = v

    client = [_Pos("KXBTC-A", _SideEnum("YES"), 100)]
    tracker = {"KXBTC-A": _State("yes", 100)}
    assert compute_position_divergences(client, tracker) == []


def test_malformed_rows_skipped_never_raise():
    # missing contract_id / non-int quantity are skipped, not crashed
    client = [_Pos("", "yes", 10), _Pos("KXBTC-A", "yes", "notint")]  # type: ignore[arg-type]
    tracker = {"KXBTC-A": _State("yes", 100)}
    div = compute_position_divergences(client, tracker)
    # only the tracker's KXBTC-A survives (client row skipped) → missing_in_client
    assert len(div) == 1 and div[0].reason == MISSING_IN_CLIENT


def test_deterministic_order_by_contract_id():
    client = _client(("KXBTC-C", "yes", 1), ("KXBTC-A", "yes", 1))
    tracker = _tracker()
    div = compute_position_divergences(client, tracker)
    assert [d.contract_id for d in div] == ["KXBTC-A", "KXBTC-C"]


def test_summarize():
    assert summarize_divergences([]) == "no client↔tracker position divergence"
    div = compute_position_divergences(
        _client(("KXBTC-A", "yes", 315)), _tracker(("KXBTC-A", "yes", 201))
    )
    s = summarize_divergences(div)
    assert "1 contract(s) diverge" in s and "quantity_mismatch=1" in s and "KXBTC-A" in s
