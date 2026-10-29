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


#: the prior's REAL venue lag in the forward fixtures (the determination capture's log)
REAL_LAG = timedelta(seconds=300)


def _d_line(markets: Sequence[dict[str, Any]], settle: datetime, *, yes: Any = ...,
            drop: str | None = None) -> str:  # fmt: skip
    """The capture's completion record of the prior EV0 (26's shape): every market's venue
    settlement_ts verbatim (``drop``: one ticker missing), its one YES ticker (default: the
    rung the fixture settles YES)."""
    prior = [m for m in markets if m["event_ticker"] == EV0]
    if yes is ...:
        (yes,) = [m["ticker"] for m in prior if m["result"] == "yes"]
    stamp = settle.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    smap = {m["ticker"]: stamp for m in prior if m["ticker"] != drop}
    return "D," + json.dumps({"event": EV0, "settlement_ts": smap, "yes_ticker": yes})


def _extract(markets: list[dict[str, Any]], candles: list[dict[str, Any]],
             extra: Sequence[str] = (), *, d: str | None = "default") -> hcf.Extract:  # fmt: skip
    lines = _m_lines(markets)
    for ev in sorted({m["event_ticker"] for m in markets}):
        lines.append(_c_line(ev, [m["ticker"] for m in markets if m["event_ticker"] == ev]))
    if d == "default":
        d = _d_line(markets, OPEN1 + REAL_LAG)
    lines += _g_lines(candles) + ([d] if d else [])
    lines += [*extra, 'S,{"snapshots": 1}']
    return hcf.parse_extract(line + "\n" for line in lines)


def _rows(ex: hcf.Extract, verdicts: list[dict[str, Any]], *, after: datetime | None = None,
          lo: str = "2026-10-25", hi: str = "2026-10-25") -> hcf.ForwardRows:  # fmt: skip
    rows = hcf.forward_rows(ex, verdicts, cadence_s=CADENCE, lo=lo, hi=hi, after=after)
    for m in rows.markets:  # what look_reader's partition stamp adds (the event partition)
        m["cluster_key"] = m["event_ticker"]
    return rows


def _view(rows: hcf.ForwardRows) -> hunt_crypto.CryptoView:
    """As the forward look builds it (look_reader.look_view): settlement required."""
    return hunt_crypto.build_view(_spec(), rows.markets, rows.candles, None, k_bands=K,
                                  cadence_s=CADENCE, require_settlement_ts=True,
                                  check_rules_text=False)  # fmt: skip


def _shape(view: hunt_crypto.CryptoView) -> tuple[Any, Any]:
    decisions = [(d.decision_id, d.decision_ts, d.tickers, d.features, d.features_as_of)
                 for d in view.book.decisions]  # fmt: skip
    snaps = sorted((s.ticker, s.observed_at, s.yes_bid, s.yes_ask)
                   for ss in view.book.snapshots.values() for s in ss)  # fmt: skip
    return decisions, snaps


# ── one function, two data sources (e2, 2026-10-28) ─────────────────────────────────────


def _train(markets: list[dict[str, Any]], candles: list[dict[str, Any]], settle: datetime,
           pop: Sequence[str] = ("B80250", "B80350", "B80450")) -> hunt_crypto.CryptoView:  # fmt: skip
    """The same event in the outcome-blind backfill store (``prior_anchor_band``: only the
    ±K rungs around the prior's settlement pulled), its prior REALLY settled at ``settle``
    (the venue's ``settlement_ts``, which FORWARD never sees)."""
    stamp = settle.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    rows = []
    for m in markets:
        m = dict(m, cluster_key=m["event_ticker"])
        if m["event_ticker"] == EV0:
            m["settlement_ts"] = stamp
        else:
            m.update(selection_rule="prior_anchor_band", rungs_band=K, anchor_event=EV0,
                     anchor_value=VALUE, anchor_source="prior_expiration_value",
                     anchor_public_ts=stamp, candles_pulled=m["ticker"].rsplit("-", 1)[1] in pop)  # fmt: skip
        rows.append(m)
    pulled = [c for c in candles if c["ticker"].rsplit("-", 1)[1] in pop]
    return hunt_crypto.build_view(_spec(), rows, pulled, None, k_bands=K, cadence_s=CADENCE,
                                  require_settlement_ts=False, check_rules_text=True)  # fmt: skip


def test_a_recorded_event_has_the_train_events_population_and_decisions() -> None:
    """One function, two data sources (e2), at a REAL venue lag: TRAIN's prior settled 300 s
    after its close (inside the fixed 900 s rule); FORWARD's rows carry no settlement
    instant. Both drop the decisions before close + 900 and keep the rest identically:
    the same population (``hunt_crypto.population``), decision ids, instants, tickers,
    features and snapshots."""
    markets, candles = _recorded()
    train = _train(markets, candles, OPEN1 + timedelta(seconds=300))
    fwd = _view(_rows(_extract(markets, candles), _verdicts(markets, EV0)))
    assert train.book.decisions, "the fixture must produce decisions"
    assert _shape(fwd) == _shape(train)
    pop = {f"{EV1}-{s}" for s in ("B80250", "B80350", "B80450")}
    assert {t for d in fwd.book.decisions for t in d.tickers} == pop
    # the prior is public at its close (this open) + 900 s on both sides: T = 15:05 and
    # 15:10 are dropped, T = 15:15 (exactly public) is the first decision
    for view in (train, fwd):
        assert view.census["dropped_before_anchor_public"] == 2
        assert view.book.decisions[0].decision_ts == OPEN1 + LAG
    # every forward decision names its EVENT, never a ticker (book_event_of's unit)
    assert all(d.decision_id.startswith(f"{EV1}@") for d in fwd.book.decisions)


@pytest.mark.parametrize(("lag_s", "kept"), [(899, True), (900, True), (901, False)])
def test_a_train_prior_that_settled_after_the_public_time_drops_the_event(
    lag_s: int, kept: bool
) -> None:
    """The mirror (tau): a venue lag over 900 s would make the fixed rule read a value not
    yet public, so the whole event is dropped (``anchor_settled_late``), and 900 s exactly is
    kept, on BOTH sides: FORWARD reads the venue's instant from the determination capture's
    log (the extract's D line) and drops it through the same build_view code."""
    markets, candles = _recorded()
    settle = OPEN1 + timedelta(seconds=lag_s)
    train = _train(markets, candles, settle)
    fwd = _view(_rows(_extract(markets, candles, d=_d_line(markets, settle)),
                      _verdicts(markets, EV0)))  # fmt: skip
    for view in (train, fwd):
        assert bool(view.book.decisions) is kept
        assert view.census.get("dropped_event:anchor_settled_late", 0) == (0 if kept else 1)
    if kept:
        assert _shape(fwd) == _shape(train)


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


def test_market_rows_are_the_venue_objects_declared_all_rungs_with_the_venues_instant() -> None:
    markets, candles = _recorded()
    rows = _rows(_extract(markets, candles), _verdicts(markets, EV0))
    by = {m["ticker"]: m for m in rows.markets}
    yes = by[f"{EV0}-B80350"]
    assert (yes["result"], yes["expiration_value"]) == ("yes", VALUE)
    # the capture's string, verbatim (never made up, never reformatted)
    assert yes["settlement_ts"] == (OPEN1 + REAL_LAG).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert by[f"{EV1}-B80350"]["settlement_ts"] is None  # no record for EV1: unknown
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


def _priced(micro: int, side: int) -> tuple[hcf.Extract, hcf.GridQuote]:
    """The recorded event with its first in-population quote's bid (side 3) or ask (4) set
    to ``micro`` micro-dollars."""
    markets, candles = _recorded()
    ex = _extract(markets, candles)
    at = int((OPEN1 + LAG).timestamp()) * NS
    i = next(i for i, q in enumerate(ex.grid)
             if q.ticker == f"{EV1}-B80350" and q.at_ns == at)  # fmt: skip
    q = ex.grid[i]
    q = hcf.GridQuote(q.ticker, q.at_ns, micro if side == 3 else q.yes_bid,
                      micro if side == 4 else q.yes_ask)  # fmt: skip
    ex.grid[i] = q
    return ex, q


@pytest.mark.parametrize("micro", [425_001, 420_001])
@pytest.mark.parametrize("side", [3, 4])
def test_a_subpenny_price_is_passed_exactly_and_dropped_by_build_view(
    side: int, micro: int
) -> None:
    """0.425001 and 0.420001 dollars: the row carries the exact six-decimal string (never
    rounded here: 0.420001 truncated would read as an exact 42c), and build_view's own candle
    loop drops that quote (is_subpenny), counted subpenny_quote; the view is still built."""
    markets, _ = _recorded()
    ex, q = _priced(micro, side)
    rows = _rows(ex, _verdicts(markets, EV0))
    key = "yes_bid_close_dollars" if side == 3 else "yes_ask_close_dollars"
    (row,) = [c for c in rows.candles
              if (c["ticker"], c["end_period_ts"]) == (q.ticker, q.at_ns // NS)]  # fmt: skip
    assert row[key] == f"0.{micro:06d}"
    assert "subpenny_quote" not in rows.census  # no forward pre-count: the view counts
    view = _view(rows)
    assert view.census[hunt_crypto.SUBPENNY_QUOTE] == 1 and view.book.decisions
    at = datetime.fromtimestamp(q.at_ns // NS, tz=UTC)
    assert all(s.observed_at != at for s in view.book.snapshots.get(q.ticker, []))


def test_a_whole_cent_six_decimal_price_fills_at_that_cent() -> None:
    """0.420000 dollars is 42c exactly: a YES buy at the trigger fills at ask 42."""
    markets, _ = _recorded()
    ex, q = _priced(420_000, 4)
    view = _view(_rows(ex, _verdicts(markets, EV0)))
    assert hunt_crypto.SUBPENNY_QUOTE not in view.census
    at = datetime.fromtimestamp(q.at_ns // NS, tz=UTC)
    (snap,) = [s for s in view.book.snapshots[q.ticker] if s.observed_at == at]
    assert snap.yes_ask == 42

    def buy(rows: Sequence[hunt.DecisionRow]) -> list[tuple[str, str, int]]:
        return [(q.ticker, "YES", 1)] if rows[0].decision_ts == at else []

    fills = hunt.rule_fills(buy, view.book, census={}, **hunt.spec_scoring(_spec()))
    assert [(f.ticker, f.side, f.ask) for f in fills] == [(q.ticker, "YES", 42)]


def test_subpenny_parity_the_one_counter_for_train_and_forward() -> None:
    """Two-sided parity (tau): the same sub-cent quote in TRAIN's candle and in FORWARD's
    grid is the ONE build_view counter, the same on both sides, and the books stay equal."""
    markets, candles = _recorded()
    at = int((OPEN1 + LAG).timestamp())
    tk = f"{EV1}-B80350"
    candles = [dict(c, yes_bid_close_dollars="0.425001")
               if (c["ticker"], c["end_period_ts"]) == (tk, at) else c for c in candles]  # fmt: skip
    train = _train(markets, candles, OPEN1 + timedelta(seconds=300))
    fwd = _view(_rows(_extract(markets, candles), _verdicts(markets, EV0)))
    assert train.census[hunt_crypto.SUBPENNY_QUOTE] == fwd.census[hunt_crypto.SUBPENNY_QUOTE] == 1
    assert _shape(fwd) == _shape(train)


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


def test_a_decision_named_after_a_ticker_refuses_never_scored_per_rung() -> None:
    """tau (#2742 review): the exposure unit is the text before '@'. A decision named
    ``<ticker>@<T>`` would make each rung its own event; book_event_of refuses it."""
    markets, candles = _recorded()
    view = _view(_rows(_extract(markets, candles), _verdicts(markets, EV0)))
    d = view.book.decisions[0]
    one = hunt.Decision(f"{d.tickers[0]}@{d.decision_ts.isoformat()}", d.decision_ts,
                        d.cluster, d.tickers, d.features, d.features_as_of)  # fmt: skip
    book = hunt.Book([one], view.book.snapshots)
    with pytest.raises(hunt.SpecRefused, match="PARTITION_EXPOSURE"):
        hunt_crypto.book_event_of(book)
    with pytest.raises(hunt.SpecRefused, match="PARTITION_EXPOSURE"):
        hunt.rule_fills(lambda rows: [], book, census={}, **hunt.spec_scoring(_spec()))
    assert set(hunt_crypto.book_event_of(view.book).values()) == {EV1}  # the real ids pass


# ── the prior's settlement instant: the capture's log, the verdicts' YES rung (tau) ──────


def _fwd(d: str | None, verdicts: list[dict[str, Any]] | None = None) -> hunt_crypto.CryptoView:
    markets, candles = _recorded()
    v = _verdicts(markets, EV0) if verdicts is None else verdicts
    rows = _rows(_extract(markets, candles, d=d), v)
    view = _view(rows)
    view.census.update({f"rows:{k}": n for k, n in rows.census.items()})
    return view


def test_an_unknown_prior_settlement_drops_the_event_fail_closed() -> None:
    """No D line (the capture before #2704's add-on, or not yet finished): the forward look
    cannot see a late settlement, so the dependent event is dropped, never kept on the
    fixed rule alone."""
    view = _fwd(None)
    assert not view.book.decisions
    assert view.census["dropped_event:anchor_settlement_unknown"] == 1
    markets, _ = _recorded()
    unread = _d_line(markets, OPEN1 + REAL_LAG).replace(f'"{EV0}-B80350": "', f'"{EV0}-B80350": "x')
    assert _fwd(unread).census["dropped_event:anchor_unparsable"] == 1  # unparsable: fails closed


@pytest.mark.parametrize("case", ["log_names_another_rung", "log_names_none", "verdicts_name_none"])
def test_the_logs_yes_rung_must_be_the_verdicts_yes_rung_both_directions(case: str) -> None:
    """The anchor's VALUE is the verdicts' YES rung, its TIME the capture's: they must name
    the same rung, or the record is unused (``forward_settlement_yes_mismatch``) and the
    dependent event dropped; never one rung's value with another's time."""
    markets, _ = _recorded()
    settle = OPEN1 + REAL_LAG
    verdicts = _verdicts(markets, EV0)
    if case == "log_names_another_rung":
        d = _d_line(markets, settle, yes=f"{EV0}-B80450")
    elif case == "log_names_none":
        d = _d_line(markets, settle, yes=None)
    else:  # the verdicts settle no YES (the log does)
        d = _d_line(markets, settle)
        verdicts = [dict(v, venue_result="no") for v in verdicts]
    view = _fwd(d, verdicts)
    assert view.census["rows:forward_settlement_yes_mismatch"] == 1
    assert not view.book.decisions
    assert _fwd(_d_line(markets, settle)).book.decisions  # the matching record: kept


def test_a_settlement_record_not_over_the_ladder_is_unused() -> None:
    markets, _ = _recorded()
    view = _fwd(_d_line(markets, OPEN1 + REAL_LAG, drop=f"{EV0}-B80150"))
    assert view.census["rows:forward_settlement_set_mismatch"] == 1
    assert view.census["dropped_event:anchor_settlement_unknown"] == 1


def test_a_null_settlement_value_is_unknown() -> None:
    markets, _ = _recorded()
    rec = json.loads(_d_line(markets, OPEN1 + REAL_LAG)[2:])
    rec["settlement_ts"][f"{EV0}-B80350"] = None
    view = _fwd("D," + json.dumps(rec))
    assert view.census["dropped_event:anchor_settlement_unknown"] == 1


def test_a_settlement_record_of_an_event_outside_the_extract_counts_nothing() -> None:
    """The capture's log holds every finished event; one the extract holds no ladder for is
    skipped without a count, so a real mismatch is never hidden among them."""
    markets, _ = _recorded()
    other = 'D,{"event": "KXBTC-26OCT2401", "settlement_ts": {"KXBTC-26OCT2401-B1": "x"}, "yes_ticker": null}'
    view = _fwd(_d_line(markets, OPEN1 + REAL_LAG))
    markets, candles = _recorded()
    rows = _rows(_extract(markets, candles, [other]), _verdicts(markets, EV0))
    assert "forward_settlement_set_mismatch" not in rows.census
    assert "forward_settlement_yes_mismatch" not in rows.census
    assert _shape(_view(rows)) == _shape(view)


def test_require_settlement_ts_has_no_default() -> None:
    markets, candles = _recorded()
    with pytest.raises(TypeError, match="require_settlement_ts"):
        hunt_crypto.build_view(_spec(), markets, candles, None, k_bands=K)  # type: ignore[call-arg]
