"""sibyl.research.hunt_crypto_forward: the crypto FORWARD quote source (crypto plan step 6).

The extract lines are SYNTHETIC, in ``scripts/hunt/crypto_book_extract.py``'s format, built
from test_hunt_crypto's TRAIN-shaped ladders (invented prices and strikes), so the one claim
that matters can be checked directly: an event recorded by the crypto recorder goes through
``hunt_crypto.build_view`` to the SAME population, decisions and snapshots as the same event
in the outcome-blind backfill store.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sibyl.research import hunt, hunt_crypto
from sibyl.research import hunt_crypto_forward as hcf
from unit.research.test_hunt_crypto import EV0, EV1, OPEN1, _ladder, _minutes, _spec

LAG = timedelta(seconds=hunt_crypto.ANCHOR_PUBLIC_LAG_S)
PRIOR_OPEN = OPEN1 - timedelta(hours=1)
CADENCE = 300
K = 1
#: The prior's settlement scalar, inside B80350 ([80300, 80399.99])
VALUE = "80312.47"
NS = 1_000_000_000


def _m_lines(markets: Iterable[dict[str, Any]]) -> list[str]:
    keys = ("ticker", "event_ticker", "strike_type", "floor_strike", "cap_strike",
            "open_time", "close_time")  # fmt: skip
    return ["M," + json.dumps({k: m[k] for k in keys}, sort_keys=True) for m in markets]


def _c_line(event: str, tickers: Sequence[str], ok: bool = True, series: str = "KXBTC") -> str:
    obj = {"series": series, "event_ticker": event, "ok": ok, "reason": "ok" if ok else "x",
           "tickers": list(tickers)}  # fmt: skip
    return "C," + json.dumps(obj, sort_keys=True)


def _g_lines(candles: Iterable[dict[str, Any]], cadence: int = CADENCE) -> list[str]:
    """A recorder grid from candle-shaped rows: the top at each grid instant (micro)."""
    out = []
    for c in candles:
        if c["end_period_ts"] % cadence:
            continue
        bid = int(round(float(c["yes_bid_close_dollars"]) * 1_000_000)) if c["has_bid"] else ""
        ask = int(round(float(c["yes_ask_close_dollars"]) * 1_000_000)) if c["has_ask"] else ""
        out.append(f"G,{c['ticker']},{c['end_period_ts'] * NS},{bid},{ask},1")
    return out


def _verdicts(markets: Iterable[dict[str, Any]], event: str) -> list[dict[str, Any]]:
    return [{"ticker": m["ticker"], "venue_result": m["result"], "venue_status": "finalized",
             "venue_expiration_value": m["expiration_value"]}
            for m in markets if m["event_ticker"] == event]  # fmt: skip


def _recorded(prior_yes: str = "B80350") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The prior (settled, YES on ``prior_yes``) and this event, full ladders, every rung
    quoted at every minute: what the recorder sees."""
    prior = _ladder(EV0, PRIOR_OPEN, yes=prior_yes, expval=VALUE, settle=OPEN1 + LAG)
    this = _ladder(EV1, OPEN1, settle=OPEN1 + timedelta(hours=1) + LAG)
    sfx = [m["ticker"].rsplit("-", 1)[1] for m in this]
    return prior + this, _minutes(EV1, OPEN1, sfx)


def _extract(markets: list[dict[str, Any]], candles: list[dict[str, Any]],
             extra: Sequence[str] = ()) -> hcf.Extract:  # fmt: skip
    lines = _m_lines(markets)
    for ev in sorted({m["event_ticker"] for m in markets}):
        lines.append(_c_line(ev, [m["ticker"] for m in markets if m["event_ticker"] == ev]))
    lines += _g_lines(candles)
    lines += [*extra, 'S,{"snapshots": 1}']
    return hcf.parse_extract(line + "\n" for line in lines)


def _rows(ex: hcf.Extract, verdicts: list[dict[str, Any]], *, after: datetime | None = None,
          lo: str = "2026-10-25", hi: str = "2026-10-25") -> hcf.ForwardRows:  # fmt: skip
    rows = hcf.forward_rows(ex, verdicts, cadence_s=CADENCE, lo=lo, hi=hi, after=after)
    for m in rows.markets:  # what look_reader's partition stamp adds (the event partition)
        m["cluster_key"] = m["event_ticker"]
    return rows


def _view(rows: hcf.ForwardRows) -> hunt_crypto.CryptoView:
    return hunt_crypto.build_view(_spec(), rows.markets, rows.candles, None, k_bands=K,
                                  cadence_s=CADENCE)  # fmt: skip


def _shape(view: hunt_crypto.CryptoView) -> tuple[Any, Any]:
    decisions = [(d.decision_id, d.decision_ts, d.tickers, d.features, d.features_as_of)
                 for d in view.book.decisions]  # fmt: skip
    snaps = sorted((s.ticker, s.observed_at, s.yes_bid, s.yes_ask)
                   for ss in view.book.snapshots.values() for s in ss)  # fmt: skip
    return decisions, snaps


# ── one function, two data sources (e2, 2026-10-28) ─────────────────────────────────────


def test_a_recorded_event_has_the_stamped_train_events_population_and_decisions() -> None:
    """The TRAIN event, pulled outcome-blind (``prior_anchor_band``: only the ±K rungs
    around the prior's settlement), and the SAME event as the recorder saw it (every rung
    quoted, declared ``all_rungs``): build_view computes the forward population itself with
    the one ``population`` function, and the books are identical. TRAIN's prior settles at
    close + ANCHOR_PUBLIC_LAG_S here, the fixed public-time rule both sides use (tau B2)."""
    markets, candles = _recorded()
    # TRAIN: the band the outcome-blind writer pulled (the containing rung B80350, +/- K)
    pop = ["B80250", "B80350", "B80450"]
    anchor = (EV0, VALUE, (OPEN1 + LAG).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    train_m = [dict(m, cluster_key=m["event_ticker"]) for m in markets]
    train_m = [
        dict(m, selection_rule="prior_anchor_band", rungs_band=K, anchor_event=anchor[0],
             anchor_value=anchor[1], anchor_source="prior_expiration_value",
             anchor_public_ts=anchor[2],
             candles_pulled=m["ticker"].rsplit("-", 1)[1] in pop)
        if m["event_ticker"] == EV1 else m for m in train_m
    ]  # fmt: skip
    train_c = [c for c in candles if c["ticker"].rsplit("-", 1)[1] in pop]
    train = hunt_crypto.build_view(_spec(), train_m, train_c, None, k_bands=K, cadence_s=CADENCE)

    fwd = _view(_rows(_extract(markets, candles), _verdicts(markets, EV0)))
    assert train.book.decisions, "the fixture must produce decisions"
    assert _shape(fwd) == _shape(train)
    assert {t for d in fwd.book.decisions for t in d.tickers} == {f"{EV1}-{s}" for s in pop}
    # the prior is public at its close (this open) + 900 s: T = 15:05 and 15:10 are dropped,
    # T = 15:15 (exactly public) is the first decision
    assert fwd.census["dropped_before_prior_settlement"] == 2
    assert fwd.book.decisions[0].decision_ts == OPEN1 + LAG


def test_the_forward_population_follows_the_prior_settlement_only() -> None:
    """Two-sided: moving the PRIOR's settled rung moves the population; this event's own
    verdict is never read by the population."""
    markets, candles = _recorded("B80350")
    base = _view(_rows(_extract(markets, candles), _verdicts(markets, EV0)))
    moved_m, _ = _recorded("B80550")
    moved_m = [dict(m, expiration_value="80512.47") if m["event_ticker"] == EV0 else m
               for m in moved_m]  # fmt: skip
    moved = _view(_rows(_extract(moved_m, candles), _verdicts(moved_m, EV0)))
    assert {t for d in moved.book.decisions for t in d.tickers} == {
        f"{EV1}-B80450", f"{EV1}-B80550", f"{EV1}-B80650"}  # fmt: skip
    own = [
        *_verdicts(markets, EV0),
        *(
            {
                "ticker": m["ticker"],
                "venue_result": "yes",
                "venue_status": "finalized",
                "venue_expiration_value": "99999",
            }
            for m in markets
            if m["event_ticker"] == EV1
        ),
    ]
    assert _shape(_view(_rows(_extract(markets, candles), own))) == _shape(base)


# ── rows ──────────────────────────────────────────────────────────────────────────────


def test_market_rows_are_the_venue_objects_declared_all_rungs_with_the_fixed_public_time() -> None:
    markets, candles = _recorded()
    rows = _rows(_extract(markets, candles), _verdicts(markets, EV0))
    by = {m["ticker"]: m for m in rows.markets}
    yes = by[f"{EV0}-B80350"]
    assert (yes["result"], yes["expiration_value"]) == ("yes", VALUE)
    assert yes["settlement_ts"] == (OPEN1 + LAG).isoformat()
    m = by[f"{EV1}-B80350"]
    assert (m["selection_rule"], m["selection_version"], m["candles_pulled"]) == (
        hunt_crypto.RULE_ALL, hunt_crypto.SELECTION_VERSION, True)  # fmt: skip
    assert all(m[k] is None for k in hcf._STAMP_NONE)
    assert (m["result"], m["expiration_value"]) == ("", "")  # no verdict for it yet
    assert m["floor_strike"] == "80300" and m["series"] == "KXBTC"


def test_an_unfinalized_verdict_is_not_an_answer() -> None:
    markets, candles = _recorded()
    v = [dict(x, venue_status="determined") for x in _verdicts(markets, EV0)]
    view = _view(_rows(_extract(markets, candles), v))
    assert view.census["dropped_event:anchor_yes_not_one"] == 1 and not view.book.decisions


def test_two_finalized_answers_for_one_ticker_refuse() -> None:
    markets, candles = _recorded()
    v = _verdicts(markets, EV0)
    v.append(dict(v[0], venue_result="yes" if v[0]["venue_result"] == "no" else "no"))
    with pytest.raises(hunt.SpecRefused, match="two finalized venue answers"):
        _rows(_extract(markets, candles), v)


def test_an_empty_side_is_a_placeholder_and_a_missing_quote_is_no_row() -> None:
    markets, candles = _recorded()
    t = int((OPEN1 + timedelta(minutes=20)).timestamp())
    tk = f"{EV1}-B80350"
    kept = [c for c in candles
            if not (c["ticker"] == f"{EV1}-B80250" and c["end_period_ts"] == t)]  # fmt: skip
    kept = [dict(c, has_bid=False) if (c["ticker"], c["end_period_ts"]) == (tk, t) else c
            for c in kept]  # fmt: skip
    rows = _rows(_extract(markets, kept), _verdicts(markets, EV0))
    (row,) = [c for c in rows.candles if (c["ticker"], c["end_period_ts"]) == (tk, t)]
    assert row["has_bid"] is False and row["yes_bid_close_dollars"] is None
    view = _view(rows)
    at = datetime.fromtimestamp(t, tz=UTC)
    (d,) = [d for d in view.book.decisions if d.decision_ts == at]
    assert f"{EV1}-B80250" not in d.tickers  # never filled from a neighbouring instant
    assert view.census["missing_grid_quote"] == 1 and view.census["placeholder_bid"] == 1
    snap = next(s for s in view.book.snapshots[tk] if s.observed_at == at)
    assert snap.yes_bid is None and snap.yes_ask is not None


@pytest.mark.parametrize("side", [3, 4])
def test_a_subpenny_side_drops_that_quote_counted(side: int) -> None:
    markets, candles = _recorded()
    ex = _extract(markets, candles)
    q = ex.grid[0]
    fields = [q.ticker, str(q.at_ns), str(q.yes_bid), str(q.yes_ask), "1"]
    fields[side - 1] = str(int(fields[side - 1]) + 5000)  # half a cent
    ex.grid[0] = hcf.parse_extract(["G," + ",".join(fields) + "\n"]).grid[0]
    rows = _rows(ex, _verdicts(markets, EV0))
    assert rows.census["subpenny_quote"] == 1
    assert (q.ticker, q.at_ns // NS) not in {
        (c["ticker"], c["end_period_ts"]) for c in rows.candles
    }
    assert len(rows.candles) == len(ex.grid) - 1 - rows.census.get("forward_quote_outside_look", 0)


def test_the_look_starts_strictly_after_registration_and_on_its_days() -> None:
    """forward_start: a quote at or before ``registered_at`` is no row, and so is one on
    an ET day outside [lo, hi]."""
    markets, candles = _recorded()
    ex = _extract(markets, candles)
    reg = OPEN1 + timedelta(minutes=30)
    rows = _rows(ex, _verdicts(markets, EV0), after=reg)
    ts = {c["end_period_ts"] for c in rows.candles}
    assert ts and min(ts) == int(reg.timestamp()) + CADENCE
    assert rows.census["forward_quote_outside_look"] > 0
    assert not _rows(ex, _verdicts(markets, EV0), lo="2026-10-26", hi="2026-10-27").candles
    assert all(d.decision_ts > reg for d in _view(rows).book.decisions)


def test_an_unverified_or_incomplete_ladder_is_dropped_never_stamped() -> None:
    markets, candles = _recorded()
    base = _extract(markets, candles)
    bad = _extract(markets, candles, extra=[_c_line(EV1, [f"{EV1}-B80350"], ok=False)])
    rows = _rows(bad, _verdicts(markets, EV0))
    assert rows.census["forward_partition_unverified"] == 1
    assert EV1 not in {m["event_ticker"] for m in rows.markets}
    full = [m["ticker"] for m in markets if m["event_ticker"] == EV1]
    one_bad = _extract(markets, candles, extra=[_c_line(EV1, full, ok=False)])  # same set
    assert _rows(one_bad, _verdicts(markets, EV0)).census["forward_partition_unverified"] == 1
    other = _extract(markets, candles, extra=[_c_line(EV1, [f"{EV1}-B80350"])])  # 2 sets
    assert _rows(other, _verdicts(markets, EV0)).census["forward_partition_unverified"] == 1
    del base.markets[f"{EV1}-B80350"]  # the venue object of one ladder rung is missing
    rows = _rows(base, _verdicts(markets, EV0))
    assert rows.census["forward_ladder_incomplete"] == 1
    assert EV1 not in {m["event_ticker"] for m in rows.markets}


def test_the_extract_refuses_two_venue_objects_for_one_ticker_and_junk() -> None:
    markets, _ = _recorded()
    (line,) = _m_lines(markets[:1])
    other = line.replace('"80100"', '"80101"')
    assert other != line
    with pytest.raises(hcf.ExtractError, match="two venue objects"):
        hcf.parse_extract([line + "\n", other + "\n"])
    for junk in ("X,1\n", "G,a,b,c\n", "G,t,1,2.5,3,1\n", "G,t,1,2000000,3,1\n", "M,[1]\n"):
        with pytest.raises(hcf.ExtractError):
            hcf.parse_extract([junk])


def test_strike_text_is_kept_exactly() -> None:
    ex = hcf.parse_extract(['M,{"ticker": "X-B1", "floor_strike": 70049.990}\n'])
    assert ex.markets["X-B1"]["floor_strike"] == "70049.990"


def test_a_second_stats_line_refuses() -> None:
    with pytest.raises(hcf.ExtractError, match="second S line"):
        hcf.parse_extract(['S,{"grid_s": 300}\n', 'S,{"grid_s": 60}\n'])
