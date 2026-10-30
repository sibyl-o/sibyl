"""sibyl.research.hunt_crypto: the crypto decision view and its one-exposure-per-event shape
(crypto hunt plan step 3; §1, §8 A3/A4/A6/A8).

The fixtures are SYNTHETIC rows in the backfill store's own shapes (``crypto_backfill``
``MARKET_SCHEMA`` / ``CANDLE_SCHEMA``), modelled on gmk's ``KXBTC-26OCT2511`` /
``KXBTC-26OCT2512`` rows (both close 2026-10-25, after the holdout firewall): 188-rung
ladders of ``between`` bands ``[floor, floor + 99.99]`` with ``less`` / ``greater`` tails,
``open_time`` / ``close_time`` on the hour, ``settlement_ts`` 2-3 minutes after the close,
one-minute candles whose first ``end_period_ts`` is open + 60 and last is the close, dollar
strings (``"0.1100"``), sparse minutes, and ``has_bid`` false on ``"0.0000"`` bids. No row is
copied from any stored file. Prices and strikes here are invented.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import random
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_crypto
from sibyl.research.hunt import DecisionRow, SpecRefused

REPO = Path(__file__).resolve().parents[3]
S = "KXBTC"
OPEN1 = datetime(2026, 10, 25, 15, 0, tzinfo=UTC)  # KXBTC-26OCT2512: 15:00Z..16:00Z (11-12 ET)
EV0, EV1, EV2 = f"{S}-26OCT2511", f"{S}-26OCT2512", f"{S}-26OCT2513"
DT = {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120}
#: The between bands' floors: B80150 = [80100, 80199.99] ... B80650 = [80600, 80699.99].
FLOORS = (80100, 80200, 80300, 80400, 80500, 80600)


def _spec(pick: str | None = "nearest_mid", **over: Any) -> dict[str, Any]:
    trade: dict[str, Any] = {"size": 1, "fill_mode": "size_unverified"}
    if pick is not None:
        trade["pick_one"] = pick
    spec = {"domain": "crypto", "decision_time": dict(DT), "trade_rule": trade}
    spec.update(over)
    return spec


def _z(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _us(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


#: The venue's CURRENT rules text (the pinned plain template: ``hunt_crypto_terms``'s module
#: docstring, the wording ``test_hunt_crypto_terms`` pins R3 on): ``rules_secondary`` verbatim.
PLAIN_RS = (
    "Not all cryptocurrency price data is the same. While checking a source like Google or "
    "Coinbase may help guide your decision, the price used to determine this market is based on "
    "CF Benchmarks' corresponding Real Time Index (RTI). At the last minute before expiration, "
    "60 RTI prices are collected. The official and final value is the average of these prices."
)
_INDEX = {"KXBTC": "Bitcoin Real-Time Index (BRTI)", "KXETH": "Ethereum Real-Time Index (ERTI)"}


def plain_rp(series: str, st: str, floor: str | None, cap: str | None, *,
             window: str = "the sixty seconds") -> str:  # fmt: skip
    """The current ``rules_primary`` of one rung (``window`` swaps the averaging clause)."""
    where = {"between": f"between {floor}-{cap}", "less": f"below {cap}",
             "greater": f"above {floor}"}[st]  # fmt: skip
    return (
        f"If the simple average of {window} of CF Benchmarks' {_INDEX[series]} before "
        f"12 PM EDT is {where} at 12 PM EDT on Oct 25, 2026, then the market resolves to Yes."
    )


def plain_market(ticker: str, series: str, st: str, floor: str | None, cap: str | None,
                 *, custom: bool = True, **over: Any) -> dict[str, Any]:  # fmt: skip
    """One venue market object (``raw_json`` decoded) in the current plain wording; ``over``
    replaces fields (``rules_primary``, ``custom_strike``, ...)."""
    m: dict[str, Any] = {
        "ticker": ticker, "strike_type": st, "rules_primary": plain_rp(series, st, floor, cap),
        "rules_secondary": PLAIN_RS,
        "custom_strike": {"round_digits": "2"} if custom else None,
        "settlement_timer_seconds": 60, "price_level_structure": "linear_cent",
    }  # fmt: skip
    m.update(over)
    return m


def _ladder(event: str, open_ts: datetime, *, close_ts: datetime | None = None,
            yes: str | None = None, expval: str = "", archive: bool = False,
            settle: datetime | None = None, series: str = S, rule: str = "all_rungs",
            band: int | None = None, anchor: tuple[str, str, str] | None = None,
            pulled: Sequence[str] | None = None,
            texts: Any = None) -> list[dict[str, Any]]:  # fmt: skip
    """One event's ladder in MARKET_SCHEMA's columns. ``yes``: the YES rung's suffix;
    ``archive``: expiration_value only on the YES rung ('' elsewhere), as old archive rows.
    The outcome-blind writer's selection stamp (crypto_backfill's STORED SELECTION METADATA,
    ``selection_version`` 2): ``rule`` (``all_rungs`` by default: every rung pulled),
    ``band`` (``rungs_band``), ``anchor`` = (``anchor_event``, ``anchor_value``,
    ``anchor_public_ts``) with ``anchor_source`` ``prior_expiration_value``, and ``pulled``
    the suffixes with ``candles_pulled`` true (None: every rung). Every row carries the
    writer's ``raw_json`` (the venue market object, :func:`plain_market`: the current plain
    rules text); ``texts`` maps a suffix (or ``"*"``) to that object's field overrides, or
    to None for a row with no ``raw_json`` at all."""
    close_ts = close_ts or open_ts + timedelta(hours=1)
    settle = settle or close_ts + timedelta(seconds=152, microseconds=413922)
    rungs = [("T80100", "less", None, "80100")]
    rungs += [(f"B{f + 50}", "between", str(f), f"{f + 99}.99") for f in FLOORS]
    rungs += [("T80699.99", "greater", "80699.99", None)]
    out = []
    for suffix, st, floor, cap in rungs:
        won = suffix == yes
        out.append({
            "series": series, "event_ticker": event, "ticker": f"{event}-{suffix}",
            "strike_type": st, "floor_strike": floor, "cap_strike": cap,
            "result": "yes" if won else "no", "status": "finalized",
            "expiration_value": expval if (won or not archive) else "",
            "settlement_value_dollars": "1.0000" if won else "0.0000",
            "settlement_ts": settle.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "open_time": _z(open_ts), "close_time": _z(close_ts), "source": "live",
            "cluster_key": f"2026-10-25|crypto|{event}",
            "selection_rule": rule, "selection_version": 2, "rungs_band": band,
            "anchor_event": anchor[0] if anchor else None,
            "anchor_value": anchor[1] if anchor else None,
            "anchor_source": "prior_expiration_value" if anchor else None,
            "anchor_public_ts": anchor[2] if anchor else None,
            "candles_pulled": pulled is None or suffix in pulled,
            "candle_skip_reason": None if pulled is None or suffix in pulled else "outside_band",
        })  # fmt: skip
        over = (texts or {}).get(suffix, (texts or {}).get("*", {}))
        if over is not None:
            obj = plain_market(f"{event}-{suffix}", series, st, floor, cap, **over)
            out[-1]["raw_json"] = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return out


def _restamp(markets, event: str, **fields: Any) -> list[dict[str, Any]]:
    """``markets`` with ``fields`` set on every row of ``event``."""
    return [dict(m, **fields) if m["event_ticker"] == event else m for m in markets]


def _pulled(markets, event: str, suffixes: Sequence[str]) -> list[dict[str, Any]]:
    """``markets`` with ``candles_pulled`` true on exactly ``suffixes`` of ``event``."""
    return [dict(m, candles_pulled=m["ticker"].rsplit("-", 1)[1] in suffixes)
            if m["event_ticker"] == event else m for m in markets]  # fmt: skip


def _dollars(cents: int) -> str:
    return f"{cents / 100:.4f}"


def _candle(ticker: str, end: datetime, bid: int, ask: int) -> dict[str, Any]:
    """One CANDLE_SCHEMA row; has_bid / has_ask judged on the close exactly as
    ``crypto_backfill.normalize_candles`` does (bid ``0`` and ask ``100`` are placeholders)."""
    b, a = _dollars(bid), _dollars(ask)
    row: dict[str, Any] = {
        "event_ticker": ticker.rsplit("-", 1)[0], "ticker": ticker,
        "end_period_ts": int(end.timestamp()), "period_interval": 1, "source": "live",
        "volume": "0.00", "open_interest": "0.00", "has_bid": bid != 0, "has_ask": ask != 100,
    }  # fmt: skip
    for side, v in (("yes_bid", b), ("yes_ask", a)):
        for k in ("open", "high", "low", "close"):
            row[f"{side}_{k}_dollars"] = v
    for k in ("open", "high", "low", "close", "mean", "previous"):
        row[f"price_{k}_dollars"] = None
    return row


def _minutes(event: str, open_ts: datetime, suffixes: Sequence[str], *, bid: int = 40,
             ask: int = 45, every: int = 60) -> list[dict[str, Any]]:  # fmt: skip
    """Candles for each suffix at every ``every`` seconds from open + 60 to the close
    (inclusive), prices varying by minute so a wrong candle is visible."""
    out = []
    for i, sfx in enumerate(suffixes):
        t = open_ts + timedelta(seconds=60)
        while t <= open_ts + timedelta(hours=1):
            m = int((t - open_ts).total_seconds() // 60)
            out.append(_candle(f"{event}-{sfx}", t, bid + (m % 5) + i, ask + (m % 5) + i))
            t += timedelta(seconds=every)
    return out


POP = ("B80350", "B80450", "B80550")  # K=1 ladder positions around B80450 (80435.70)
SETTLE0 = OPEN1 + timedelta(seconds=300)
#: EV0's anchor is public at its close (OPEN1) + ANCHOR_PUBLIC_LAG_S: 15:15Z (tau B2).
PUBLIC1 = OPEN1 + timedelta(seconds=hunt_crypto.ANCHOR_PUBLIC_LAG_S)
ANCHOR1 = (EV0, "80435.70", _us(SETTLE0))
MARKETS = _ladder(EV0, OPEN1 - timedelta(hours=1), yes="B80450", expval="80435.70",
                  settle=SETTLE0) + _ladder(
    EV1, OPEN1, yes="B80550", expval="80532.45", rule="prior_anchor_band", band=1,
    anchor=ANCHOR1, pulled=POP)  # fmt: skip
CANDLES = _minutes(EV1, OPEN1, ("B80350", "B80450", "B80550", "B80650", "T80100"))


def _view(markets=None, candles=None, verdicts=None, *, k: int = 1, cadence: int = 300,
          spec=None) -> hunt_crypto.CryptoView:  # fmt: skip
    return hunt_crypto.build_view(
        spec or _spec(),
        MARKETS if markets is None else markets,
        CANDLES if candles is None else candles,
        verdicts,
        k_bands=k,
        cadence_s=cadence,
        require_settlement_ts=False,
        check_rules_text=True,  # a TRAIN view: every market's own rules text is checked
    )


def _snap_at(view, ticker: str, t: datetime):
    return [s for s in view.book.snapshots.get(ticker, []) if s.observed_at == t]


def _buy_all_yes(rows: Sequence[DecisionRow]) -> list[tuple[str, str, int]]:
    return [(r.ticker, "YES", 1) for r in rows]


def _buy_all_no(rows: Sequence[DecisionRow]) -> list[tuple[str, str, int]]:
    return [(r.ticker, "NO", 1) for r in rows]


def _run(view, rule=_buy_all_yes, spec=None, census=None):
    return hunt_crypto.run_rule(
        spec or _spec(), rule, view, census={} if census is None else census
    )


# ── the spec and the harness shape ──────────────────────────────────────────────


def test_crypto_has_weathers_trigger_shape_and_requires_pick_one() -> None:
    assert hunt.DECISION_TIME_SHAPES["crypto"] == hunt.DECISION_TIME_SHAPES["weather"]
    assert hunt.DECISION_TIME_SHAPES["crypto"] == (
        hunt.TRIGGER_ANCHOR,
        0,
        hunt.FILL_MODE_SIZE_UNVERIFIED,
    )
    assert hunt.fills_at_trigger(_spec())
    for pick in hunt.PICK_ONE_MODES:
        assert hunt.decision_time_problems(_spec(pick)) == []
    assert hunt.PICK_ONE_MODES == ("nearest_mid", "cheapest_ask", "highest_ask")
    for bad in (None, "", "nearest", "NEAREST_MID", 1):
        problems = hunt.decision_time_problems(_spec(bad))
        assert any("pick_one" in p for p in problems), bad
        with pytest.raises(SpecRefused, match="pick_one"):
            hunt_crypto.check_spec(_spec(bad))


def test_pick_one_is_refused_where_it_is_never_applied() -> None:
    weather = {"domain": "weather", "decision_time": dict(DT),
               "trade_rule": {"size": 1, "fill_mode": "size_unverified"}}  # fmt: skip
    assert hunt.decision_time_problems(weather) == []
    weather["trade_rule"]["pick_one"] = "nearest_mid"
    assert any("pick_one" in p for p in hunt.decision_time_problems(weather))


@pytest.mark.parametrize(
    "over",
    [{"domain": "weather"}, {"decision_time": {**DT, "offset_s": 1}},
     {"decision_time": {**DT, "quote_max_age_s": 121}},
     {"trade_rule": {"size": 1, "pick_one": "nearest_mid"}}],
)  # fmt: skip
def test_any_other_spec_is_refused(over) -> None:
    with pytest.raises(SpecRefused):
        _view(spec=_spec(**over))


# ── decisions: one per (event, grid instant) ────────────────────────────────────


def test_one_decision_per_event_grid_instant_with_its_features() -> None:
    v = _view()
    ds = v.book.decisions
    # the prior's anchor is public at its close + 900 s, so the grid runs 15:15 .. 15:55
    assert [d.decision_ts for d in ds] == [PUBLIC1 + timedelta(seconds=300 * i) for i in range(9)]
    d = ds[0]
    t = PUBLIC1
    assert d.decision_id == f"{EV1}@{t.isoformat()}" and d.features_as_of == d.decision_ts == t
    assert d.cluster == f"2026-10-25|crypto|{EV1}"
    # in-population rungs WITH a candle at t: B80650 and the T80100 tail have candles but
    # are outside K=1 ladder positions of the rung containing the anchor
    assert d.tickers == tuple(sorted(f"{EV1}-{s}" for s in POP))
    assert d.features == {
        "ttc_h": {tk: pytest.approx(45 / 60) for tk in d.tickers},
        "series": S, "et_date": "2026-10-25", "close_ts": (OPEN1 + timedelta(hours=1)).isoformat(),
    }  # fmt: skip
    assert v.event_of[f"{EV1}-B80450"] == EV1
    assert v.census["k_bands"] == 1 and v.census["cadence_s"] == 300
    assert v.census["decisions"] == 9


def test_a_grid_row_at_t_uses_the_candle_ending_at_t_and_ignores_off_grid_minutes() -> None:
    t = PUBLIC1 + timedelta(seconds=300)
    tk = f"{EV1}-B80450"
    candles = [c for c in CANDLES if c["ticker"] != tk]
    candles += [_candle(tk, t - timedelta(seconds=60), 10, 12), _candle(tk, t, 30, 33),
                _candle(tk, t + timedelta(seconds=60), 70, 72)]  # fmt: skip
    v = _view(candles=candles)
    (s,) = _snap_at(v, tk, t)
    assert (s.yes_bid, s.yes_ask) == (30, 33)
    # the off-grid minutes (t - 60, t + 60) are no snapshot at all
    assert [x.observed_at for x in v.book.snapshots[tk]] == [t]


def test_the_candle_ending_at_close_is_excluded_and_close_minus_60_is_kept() -> None:
    close = OPEN1 + timedelta(hours=1)
    v = _view(cadence=60)
    tk = f"{EV1}-B80450"
    assert _snap_at(v, tk, close) == []
    assert all(d.decision_ts < close for d in v.book.decisions)
    assert v.book.decisions[-1].decision_ts == close - timedelta(seconds=60)
    assert len(_snap_at(v, tk, close - timedelta(seconds=60))) == 1
    # one excluded close candle per candled in-population rung (3), nothing past the close
    assert v.census["close_candle_excluded"] == 3
    # the grid itself stops before the close: 15:01..15:59 is 59 instants, 14 before the
    # prior's anchor is public (15:15), 45 decisions, and no instant AT the close
    assert v.census["dropped_before_anchor_public"] == 14 and v.census["decisions"] == 45
    assert "grid_instant_no_quote" not in v.census
    late = [*CANDLES, _candle(tk, close + timedelta(seconds=60), 50, 52)]
    assert _view(markets=None, candles=late, cadence=60).book == v.book


def test_a_placeholder_side_is_none_and_a_has_bid_false_no_never_fills() -> None:
    t = PUBLIC1
    tk = f"{EV1}-B80450"
    candles = [c for c in CANDLES if c["ticker"] != tk]
    candles += [_candle(tk, t, 0, 7), _candle(tk, t + timedelta(seconds=300), 3, 100)]
    v = _view(candles=candles)
    (s0,) = _snap_at(v, tk, t)
    (s1,) = _snap_at(v, tk, t + timedelta(seconds=300))
    assert (s0.yes_bid, s0.yes_ask) == (None, 7) and s0.ask("NO") == (None, 0)
    assert (s1.yes_bid, s1.yes_ask) == (3, None) and s1.ask("YES") == (None, 0)
    assert v.census["placeholder_bid"] == 1 and v.census["placeholder_ask"] == 1
    # the flag, not the price, decides: a has_bid=false row is None whatever its close says
    odd = _candle(tk, t, 5, 7) | {"has_bid": False}
    (s2,) = _snap_at(_view(candles=[*candles[:-2], odd]), tk, t)
    assert s2.yes_bid is None

    def no_on_b80450(rows):
        return [(r.ticker, "NO", 1) for r in rows if r.ticker == tk]

    # the harness's own run_rule: the placeholder NO has no ask (counted, never a 100c fill)
    bare: dict[str, int] = {}
    hunt.run_rule(no_on_b80450, v.book, quote_max_age_s=120, census=bare,
                  size_unverified=True, fill_at_trigger=True)  # fmt: skip
    assert bare["no_ask"] == 1
    # through the crypto run: unfillable at t, so the event is NOT spent there
    census: dict[str, int] = {}
    fills = _run(v, no_on_b80450, census=census)
    assert all(f.decision_id != f"{EV1}@{t.isoformat()}" for f in fills)
    assert census["pick_one_unfillable"] == 1 and "no_ask" not in census
    # and the next fillable decision is the one that fills (YES at 7c would have been at t)
    assert fills[0].decision_id == f"{EV1}@{(t + timedelta(seconds=300)).isoformat()}"
    assert fills[0].ask == 97


# ── a sub-cent quote is dropped (that quote) and counted, never a refusal (tau B3) ──


def _at(candles, tk: str, t: datetime, **fields: Any) -> list[dict[str, Any]]:
    """``candles`` with ``fields`` set on ``tk``'s candle ending at ``t``."""
    end = int(t.timestamp())
    return [dict(c, **fields) if (c["ticker"], c["end_period_ts"]) == (tk, end) else c
            for c in candles]  # fmt: skip


@pytest.mark.parametrize("side", ["yes_bid", "yes_ask"])
def test_a_subpenny_quote_is_dropped_and_counted_not_refused(side: str) -> None:
    t, tk = PUBLIC1, f"{EV1}-B80450"
    v = _view(candles=_at(CANDLES, tk, t, **{f"{side}_close_dollars": "0.4550"}))
    assert v.census["subpenny_quote"] == 1
    assert _snap_at(v, tk, t) == []  # that quote is no row (a missing minute, never rounded)
    (d,) = [d for d in v.book.decisions if d.decision_ts == t]
    assert tk not in d.tickers and len(d.tickers) == 2
    clean = _view()
    assert "subpenny_quote" not in clean.census
    assert [x.decision_id for x in v.book.decisions] == [
        x.decision_id for x in clean.book.decisions
    ]
    assert v.census["missing_grid_quote"] == clean.census.get("missing_grid_quote", 0) + 1


@pytest.mark.parametrize(
    ("fields", "refused"),
    [
        ({"yes_bid_close_dollars": "abc", "yes_ask_close_dollars": "0.4550"}, True),
        ({"yes_bid_close_dollars": "0.4100", "yes_ask_close_dollars": "0.4550"}, False),
        ({"has_bid": "true", "yes_ask_close_dollars": "0.4550"}, True),
    ],
)
def test_a_malformed_side_next_to_a_subcent_side_refuses(fields, refused) -> None:
    """Review of #2743 (tau): both sides are validated before the sub-cent drop, so a
    malformed side (or flag) is refused, never hidden as a ``subpenny_quote``; a
    well-formed pair with a sub-cent ask is the plain drop (the other side of the bound)."""
    candles = _at(CANDLES, f"{EV1}-B80450", PUBLIC1, **fields)
    if refused:
        with pytest.raises(SpecRefused):
            _view(candles=candles)
    else:
        assert _view(candles=candles).census["subpenny_quote"] == 1


@pytest.mark.parametrize(
    ("fields", "refused"),
    [
        ({"period_interval": 5}, True),
        ({"period_interval": 1}, False),
        ({"event_ticker": f"{EV0}"}, True),
        ({"event_ticker": f"{EV1}"}, False),
    ],
)
def test_a_subcent_candle_with_a_bad_shape_refuses(fields, refused) -> None:
    """Stricter than main (review of #2743, accepted): an in-population sub-cent candle is
    shape-checked (period_interval 1, keyed under its own event) BEFORE the sub-cent drop,
    so a malformed one refuses instead of being dropped silently. Both sides pinned."""
    candles = _at(CANDLES, f"{EV1}-B80450", PUBLIC1, yes_ask_close_dollars="0.4550", **fields)
    if refused:
        with pytest.raises(SpecRefused):
            _view(candles=candles)
    else:
        assert _view(candles=candles).census["subpenny_quote"] == 1


def test_an_out_of_population_subpenny_candle_is_not_counted() -> None:
    """``subpenny_quote`` counts in-population, distinct candles only (#2742 follow-up,
    tau): a sub-cent candle of a rung outside the population is an out-of-population
    candle like any other, never a sub-cent drop."""
    t, out = PUBLIC1, f"{EV1}-B80650"
    assert out.rsplit("-", 1)[1] not in POP
    v, clean = _view(candles=_at(CANDLES, out, t, yes_ask_close_dollars="0.4550")), _view()
    assert "subpenny_quote" not in v.census
    assert v.census["candles_out_of_population"] == clean.census["candles_out_of_population"]
    assert v.book == clean.book


def test_an_off_grid_subpenny_candle_is_counted_off_grid_not_subpenny() -> None:
    """Review of #2743: ``subpenny_quote`` counts only the grid rows a sub-cent quote costs.
    A sub-cent candle at an off-grid minute (cadence 300) was never going to be a row, so it
    stays ``candles_off_grid``; the same quote ON the grid is one ``subpenny_quote`` and one
    missing grid row."""
    rung, clean = f"{EV1}-B80450", _view()
    off = _view(candles=_at(CANDLES, rung, PUBLIC1 + timedelta(seconds=60),
                            yes_ask_close_dollars="0.4550"))  # fmt: skip
    assert "subpenny_quote" not in off.census
    assert off.census["candles_off_grid"] == clean.census["candles_off_grid"]
    assert off.book == clean.book
    on = _view(candles=_at(CANDLES, rung, PUBLIC1, yes_ask_close_dollars="0.4550"))
    assert on.census["subpenny_quote"] == 1
    assert on.census["candles_off_grid"] == clean.census["candles_off_grid"]
    assert on.book != clean.book


def test_an_identical_duplicate_subpenny_candle_counts_once() -> None:
    """The order, per candle: population filter, then the duplicate / conflict check, then
    the sub-cent drop. So the first copy of a sub-cent candle counts ``subpenny_quote`` once
    and an identical second copy counts ``duplicate_candle`` (never a second
    ``subpenny_quote``)."""
    t, tk = PUBLIC1, f"{EV1}-B80450"
    candles = _at(CANDLES, tk, t, yes_bid_close_dollars="0.4150")
    (sub,) = [c for c in candles
              if (c["ticker"], c["end_period_ts"]) == (tk, int(t.timestamp()))]  # fmt: skip
    once, twice = _view(candles=candles), _view(candles=[*candles, dict(sub)])
    assert once.census["subpenny_quote"] == 1 and "duplicate_candle" not in once.census
    assert twice.census["subpenny_quote"] == 1 and twice.census["duplicate_candle"] == 1
    assert twice.book == once.book


def test_a_placeholder_side_or_a_malformed_value_is_not_subpenny() -> None:
    t, tk = PUBLIC1, f"{EV1}-B80450"
    # a placeholder side's value is never read (has_bid false), whatever it says
    assert not hunt_crypto.is_subpenny(_candle(tk, t, 0, 45) | {"yes_bid_close_dollars": "0.0050"})
    assert not hunt_crypto.is_subpenny(_candle(tk, t, 40, 45) | {"yes_ask_close_dollars": None,
                                                                 "has_ask": False})  # fmt: skip
    # a malformed value is not a sub-cent one: the view still refuses it
    for raw in ("0.45x", "-0.4550", "4.55e-1", " 0.4550"):
        assert not hunt_crypto.is_subpenny(_candle(tk, t, 40, 45) | {"yes_ask_close_dollars": raw})
        with pytest.raises(SpecRefused, match="yes_ask"):
            _view(candles=_at(CANDLES, tk, t, yes_ask_close_dollars=raw))
    # is_subpenny is exactly dollars_to_cents_exact's sub-cent refusal on a well-formed value
    for raw, sub in (("0.4500", False), ("0.45", False), ("1.0000", False), ("0.4550", True),
                     ("0.455", True), ("0.4501", True), ("0.00001", True)):  # fmt: skip
        assert (
            hunt_crypto.is_subpenny(_candle(tk, t, 40, 45) | {"yes_ask_close_dollars": raw}) is sub
        )
        if sub:
            with pytest.raises(ValueError, match="sub-cent"):
                hunt_crypto.dollars_to_cents_exact(raw)
        else:
            hunt_crypto.dollars_to_cents_exact(raw)


def test_a_missing_minute_is_no_row_never_forward_filled() -> None:
    t = OPEN1 + timedelta(seconds=900)
    tk = f"{EV1}-B80450"
    candles = [
        c for c in CANDLES if not (c["ticker"] == tk and c["end_period_ts"] == int(t.timestamp()))
    ]
    v = _view(candles=candles)
    assert _snap_at(v, tk, t) == []
    (d,) = [d for d in v.book.decisions if d.decision_ts == t]
    assert tk not in d.tickers and len(d.tickers) == 2
    assert v.census["missing_grid_quote"] == _view().census.get("missing_grid_quote", 0) + 1
    # an instant with NO in-population quote is no decision at all
    pop = {f"{EV1}-{s}" for s in POP}
    bare = [
        c for c in CANDLES if not (c["ticker"] in pop and c["end_period_ts"] == int(t.timestamp()))
    ]
    assert all(d.decision_ts != t for d in _view(candles=bare).book.decisions)


def test_look_ahead_probe_bumping_quotes_after_t_changes_nothing_at_or_before_t() -> None:
    v = _view()
    t0 = OPEN1 + timedelta(seconds=1500)
    bumped = []
    for c in CANDLES:
        c = dict(c)
        if c["end_period_ts"] > int(t0.timestamp()):
            for k in ("yes_bid_close_dollars", "yes_ask_close_dollars"):
                c[k] = _dollars(min(99, int(round(float(c[k]) * 100)) + 9))
        bumped.append(c)
    w = _view(candles=bumped)
    early = [d for d in v.book.decisions if d.decision_ts <= t0]
    assert early and early == [d for d in w.book.decisions if d.decision_ts <= t0]
    for tk, snaps in v.book.snapshots.items():
        assert [s for s in snaps if s.observed_at <= t0] == [
            s for s in w.book.snapshots[tk] if s.observed_at <= t0
        ]

    def cheap_yes(rows):
        return [(r.ticker, "YES", 1) for r in rows if (r.quote.yes_ask or 0) >= 46]

    assert _run(v, cheap_yes)[0].decision_id == _run(w, cheap_yes)[0].decision_id
    # and the off-grid minutes are never read: bumping only them changes nothing at all
    off = [dict(c, yes_ask_close_dollars="0.9900") if c["end_period_ts"] % 300 else c
           for c in CANDLES]  # fmt: skip
    assert _view(candles=off).book == v.book


# ── the rung population: the PRIOR event's settlement only ──────────────────────


def _tickers(view) -> set[str]:
    return {t for d in view.book.decisions for t in d.tickers}


def test_the_population_ignores_this_events_outcome_and_follows_the_priors() -> None:
    base = _view()
    assert _tickers(base) == {f"{EV1}-{s}" for s in POP}
    rng = random.Random(7)
    for _ in range(5):
        markets = copy.deepcopy(MARKETS)
        own = [m for m in markets if m["event_ticker"] == EV1]
        results = [m["result"] for m in own]
        rng.shuffle(results)
        for m, r in zip(own, results, strict=True):
            m["result"] = r
            m["expiration_value"] = rng.choice(["", "80150.00", "80699.99", "x"])
        assert _view(markets=markets).book == base.book
    for m in (m for m in MARKETS if m["event_ticker"] == EV1):
        scrubbed = [dict(x, result="", expiration_value="") if x is m else x for x in MARKETS]
        assert _view(markets=scrubbed).book == base.book
    # the prior's value moves the band (B80450 -> B80250): the population changes
    moved = [dict(m, expiration_value="80250.00") if m["event_ticker"] == EV0 else m
             for m in MARKETS]  # fmt: skip
    moved = [dict(m, result="yes" if m["ticker"].endswith("B80250") else "no")
             if m["event_ticker"] == EV0 else m for m in moved]  # fmt: skip
    # (the writer, anchored on the moved prior, stamped and pulled the moved band)
    moved = _pulled(_restamp(moved, EV1, anchor_value="80250.00"), EV1,
                    ("B80150", "B80250", "B80350"))  # fmt: skip
    candles = _minutes(EV1, OPEN1, ("B80150", "B80250", "B80350", "B80450", "T80100"))
    assert _tickers(_view(markets=moved, candles=candles)) == {
        f"{EV1}-{s}" for s in ("B80150", "B80250", "B80350")
    }
    assert _tickers(_view(candles=candles)) == {f"{EV1}-{s}" for s in ("B80350", "B80450")}


def _all_rungs(markets, event: str = EV1) -> list[dict[str, Any]]:
    """``event`` restamped as the writer's full-ladder pull (``--all-rungs``)."""
    return _restamp(markets, event, selection_rule="all_rungs", rungs_band=None,
                    anchor_event=None, anchor_value=None, anchor_source=None,
                    anchor_public_ts=None, candles_pulled=True,
                    candle_skip_reason=None)  # fmt: skip


def test_k_bands_counts_ladder_positions_and_a_tail_is_in_only_within_k() -> None:
    # the ladder by strike position: T80100 B80150 B80250 B80350 [B80450] B80550 B80650
    # T80699.99; the anchor 80435.70 is in B80450 (position 4)
    candles = _minutes(EV1, OPEN1, ("B80150", "B80250", "B80350", "B80450", "B80550",
                                    "B80650", "T80100", "T80699.99"))  # fmt: skip
    full = _all_rungs(MARKETS)
    k0 = _tickers(_view(markets=full, candles=candles, k=0))
    assert k0 == {f"{EV1}-B80450"}
    k2 = _tickers(_view(markets=full, candles=candles, k=2))
    assert k2 == {f"{EV1}-{s}" for s in ("B80250", "B80350", "B80450", "B80550", "B80650")}
    k3 = _tickers(_view(markets=full, candles=candles, k=3))
    assert k3 == {f"{EV1}-{s}" for s in ("B80150", "B80250", "B80350", "B80450", "B80550",
                                         "B80650", "T80699.99")}  # fmt: skip
    k4 = _tickers(_view(markets=full, candles=candles, k=4))
    assert k4 == {f"{EV1}-{s}" for s in ("T80100", "B80150", "B80250", "B80350", "B80450",
                                         "B80550", "B80650", "T80699.99")}  # fmt: skip
    for bad in (-1, True, 1.0):
        with pytest.raises(SpecRefused, match="k_bands"):
            _view(k=bad)


def test_strikes_come_from_the_market_fields_never_the_ticker() -> None:
    # B80450's ticker suffix lies: its fields put it at [80100, 80199.99], 3 bands away
    lie = [dict(m, floor_strike="80100", cap_strike="80199.99", ticker=m["ticker"])
           if m["ticker"] == f"{EV1}-B80450" else m for m in MARKETS]  # fmt: skip
    lie = [dict(m, floor_strike="80400", cap_strike="80499.99")
           if m["ticker"] == f"{EV1}-B80150" else m for m in lie]  # fmt: skip
    candles = _minutes(EV1, OPEN1, ("B80150", "B80450"))
    assert _tickers(_view(markets=_all_rungs(lie), candles=candles)) == {f"{EV1}-B80150"}


def test_the_anchor_is_the_priors_yes_rung_in_archive_rows() -> None:
    archive = [m for m in MARKETS if m["event_ticker"] != EV0] + _ladder(
        EV0, OPEN1 - timedelta(hours=1), yes="B80450", expval="80435.70", archive=True,
        settle=OPEN1 + timedelta(seconds=300))  # fmt: skip
    assert sum(1 for m in archive if m["event_ticker"] == EV0 and m["expiration_value"]) == 1
    assert _view(markets=archive).book == _view().book


@pytest.mark.parametrize(
    ("prior", "reason"),
    [
        ({"yes": None, "expval": "80435.70"}, "anchor_yes_not_one"),
        ({"yes": "B80450", "expval": "", "archive": True}, "anchor_unparsable"),
        ({"yes": "B80450", "expval": "n/a"}, "anchor_unparsable"),
    ],
)  # fmt: skip
def test_a_prior_without_one_parsable_yes_anchor_drops_the_event(prior, reason) -> None:
    markets = [m for m in MARKETS if m["event_ticker"] != EV0] + _ladder(
        EV0, OPEN1 - timedelta(hours=1), settle=OPEN1 + timedelta(seconds=300), **prior
    )
    v = _view(markets=markets)
    assert v.book.decisions == [] and v.census[f"dropped_event:{reason}"] == 1


def test_two_yes_rungs_on_the_prior_drop_the_event() -> None:
    markets = [dict(m, result="yes") if m["ticker"] == f"{EV0}-B80550" else m for m in MARKETS]
    v = _view(markets=markets)
    assert v.book.decisions == [] and v.census["dropped_event:anchor_yes_not_one"] == 1


# ── the anchor's public time: prior close + ANCHOR_PUBLIC_LAG_S (tau B2) ───────────


def test_the_anchor_public_lag_is_900_s() -> None:
    assert hunt_crypto.ANCHOR_PUBLIC_LAG_S == 900
    assert hunt_crypto.anchor_public_at(OPEN1) == OPEN1 + timedelta(seconds=900)


@pytest.mark.parametrize(("delta_s", "dropped"), [(-1, True), (0, False), (1, False)])
def test_a_decision_at_close_plus_900_is_kept_and_at_899_dropped(delta_s, dropped) -> None:
    t = OPEN1 + timedelta(seconds=900 + delta_s)
    assert hunt_crypto.before_anchor_public(t, OPEN1) is dropped


@pytest.mark.parametrize(("cadence", "first", "before"), [(60, 900, 14), (300, 900, 2)])
def test_the_view_drops_decisions_before_the_public_time(cadence, first, before) -> None:
    # EV0 settled at its close + 300 s: the fixed rule (900 s), not the settlement, decides
    v = _view(cadence=cadence)
    assert v.book.decisions[0].decision_ts == OPEN1 + timedelta(seconds=first)
    assert v.census["dropped_before_anchor_public"] == before
    assert "dropped_event:anchor_settled_late" not in v.census


def test_a_300_s_venue_lag_still_waits_for_close_plus_900() -> None:
    """tau B2: the prior settled at its close + 300 s (SETTLE0), yet on a 1-minute grid the
    decision at open + 600 is ABSENT and the first is at exactly open + 900 (open + 840, the
    last grid instant before it, is absent too: the bound from both sides)."""
    assert SETTLE0 == OPEN1 + timedelta(seconds=300)
    ts = {d.decision_ts for d in _view(cadence=60).book.decisions}
    assert OPEN1 + timedelta(seconds=600) not in ts
    assert OPEN1 + timedelta(seconds=840) not in ts
    assert OPEN1 + timedelta(seconds=900) in ts
    assert min(ts) == OPEN1 + timedelta(seconds=900)


def test_a_subpenny_drop_never_hides_two_different_candles() -> None:
    """Review of #2742: a conflicting duplicate whose value is sub-cent still refuses."""
    (c,) = [c for c in CANDLES if c["ticker"] == f"{EV1}-B80450"
            and c["end_period_ts"] == int((OPEN1 + timedelta(minutes=20)).timestamp())]  # fmt: skip
    sub = dict(c, yes_bid_close_dollars="0.4150")
    with pytest.raises(hunt.SpecRefused, match="two different candles"):
        _view(candles=[*CANDLES, sub])
    with pytest.raises(hunt.SpecRefused, match="two different candles"):
        _view(candles=[sub, *CANDLES])  # the sub-cent copy first: it is still seen
    # an identical duplicate is still just counted
    assert _view(candles=[*CANDLES, dict(c)]).census["duplicate_candle"] == 1


def _prior_settled(delta_s: int | None, *, rule: str = "banded"):
    """MARKETS with EV0 settled at its close + 900 + ``delta_s`` (None: no settlement_ts on
    its rows, the FORWARD shape) and EV1 stamped to match (``rule`` "all": all_rungs)."""
    settle = OPEN1 + timedelta(seconds=900 + (delta_s or 0))
    prior = _ladder(EV0, OPEN1 - timedelta(hours=1), yes="B80450", expval="80435.70",
                    settle=settle)  # fmt: skip
    if delta_s is None:
        prior = [dict(m, settlement_ts=None) for m in prior]
    markets = [m for m in MARKETS if m["event_ticker"] != EV0] + prior
    if rule == "all":
        return _all_rungs(markets)
    return _restamp(markets, EV1, anchor_public_ts=_us(settle))


@pytest.mark.parametrize("rule", ["banded", "all"])
@pytest.mark.parametrize(("delta_s", "late"), [(-1, False), (0, False), (1, True)])
def test_a_prior_settled_after_close_plus_900_drops_the_whole_event(rule, delta_s, late) -> None:
    v = _view(markets=_prior_settled(delta_s, rule=rule))
    assert v.census.get("dropped_event:anchor_settled_late", 0) == int(late)
    if late:  # the WHOLE event, including its decisions after the real settlement
        assert v.book.decisions == [] and v.census["events"] == 0
    else:
        assert v.book.decisions[0].decision_ts == PUBLIC1 and v.census["events"] == 1
    p = hunt_crypto.prior_anchor([m for m in _prior_settled(delta_s) if m["event_ticker"] == EV0])
    assert isinstance(p, hunt_crypto.Anchor)
    assert hunt_crypto.anchor_settled_late(p, OPEN1) is late


def test_without_a_settlement_ts_the_fixed_rule_alone_applies() -> None:
    """The FORWARD shape (all_rungs, no settlement instant on the prior's rows)."""
    markets = _prior_settled(None, rule="all")
    (yes,) = [m for m in markets if m["event_ticker"] == EV0 and m["result"] == "yes"]
    assert yes["settlement_ts"] is None
    anchor = hunt_crypto.prior_anchor([m for m in markets if m["event_ticker"] == EV0])
    assert isinstance(anchor, hunt_crypto.Anchor) and anchor.settled_at is None
    assert not hunt_crypto.anchor_settled_late(anchor, OPEN1)
    v = _view(markets=markets)
    assert v.book.decisions[0].decision_ts == PUBLIC1
    assert "dropped_event:anchor_settled_late" not in v.census
    # the same as the TRAIN rows whose prior settled before the public time
    assert v.book == _view(markets=_prior_settled(-600, rule="all")).book
    # '' is absent too; a present non-instant still refuses the anchor (fail closed)
    blank = [dict(m, settlement_ts="") if m["event_ticker"] == EV0 else m for m in markets]
    assert _view(markets=blank).book == v.book
    junk = [dict(m, settlement_ts="soon") if m["event_ticker"] == EV0 else m for m in markets]
    assert _view(markets=junk).census["dropped_event:anchor_unparsable"] == 1
    # a banded stamp needs the real settlement instant to cross-check against
    banded = _prior_settled(None)
    assert _view(markets=banded).census["dropped_event:anchor_public_ts_mismatch"] == 1


# ── v1 population: hourlies only, anchored on the preceding hourly ──────────────


def test_dailies_and_weeklies_are_excluded_and_counted() -> None:
    # the 17:00 ET daily: opens 20:00Z the day before, closes 21:00Z (EDT)
    d_open, d_close = datetime(2026, 10, 25, 20, tzinfo=UTC), datetime(2026, 10, 26, 21, tzinfo=UTC)
    daily = _ladder(f"{S}-26OCT2617", d_open, close_ts=d_close, yes="B80450", expval="80435.70")
    w_open = datetime(2026, 10, 23, 21, tzinfo=UTC)
    weekly = _ladder(f"{S}-26OCT3017", w_open, close_ts=datetime(2026, 10, 30, 21, tzinfo=UTC),
                     yes="B80450", expval="80435.70")  # fmt: skip
    candles = [*CANDLES, *_minutes(f"{S}-26OCT2617", d_close - timedelta(hours=1), ("B80450",))]
    v = _view(markets=[*MARKETS, *daily, *weekly], candles=candles)
    assert {d.decision_id.split("@")[0] for d in v.book.decisions} == {EV1}
    assert v.census["excluded_event:not_hourly"] == 2


def test_the_1800_hourly_is_anchored_on_the_1700_daily_that_closes_at_its_open() -> None:
    # KXBTC-26OCT2517: the 17:00 ET daily, 25 h, opens 20:00Z the day before, closes 21:00Z
    d_close = datetime(2026, 10, 25, 21, tzinfo=UTC)
    daily_ev, after = f"{S}-26OCT2517", f"{S}-26OCT2518"
    d_settle = d_close + timedelta(seconds=150)
    daily = _ladder(daily_ev, d_close - timedelta(hours=25), close_ts=d_close,
                    yes="B80250", expval="80222.10", settle=d_settle)  # fmt: skip
    hourly = _ladder(after, d_close, yes="B80450", expval="80400.00", rule="prior_anchor_band",
                     band=1, anchor=(daily_ev, "80222.10", _us(d_settle)),
                     pulled=("B80150", "B80250", "B80350"))  # fmt: skip
    candles = [*CANDLES, *_minutes(after, d_close, ("B80150", "B80250", "B80350", "B80450"))]
    v = _view(markets=[*MARKETS, *daily, *hourly], candles=candles)
    mine = [d for d in v.book.decisions if d.decision_id.startswith(after)]
    assert mine and {t for d in mine for t in d.tickers} == {
        f"{after}-{s}" for s in ("B80150", "B80250", "B80350")
    }
    # the daily itself is not a decision event, and EV0 has no prior (the slice's first)
    assert v.census["excluded_event:not_hourly"] == 1
    assert v.census["dropped_event:no_prior"] == 1
    # a weekly closing at the same instant is never a prior (else the daily is ambiguous)
    weekly = _ladder(f"{S}-26OCT2517W", d_close - timedelta(days=7), close_ts=d_close,
                     yes="B80650", expval="80655.00")  # fmt: skip
    w = _view(markets=[*MARKETS, *daily, *weekly, *hourly], candles=candles)
    assert [d for d in w.book.decisions if d.decision_id.startswith(after)] == mine
    assert "dropped_event:prior_ambiguous" not in w.census


def test_a_daily_only_era_hourly_is_never_anchored_24h_back() -> None:
    # the only event before it is a daily that closed 24 h before this hourly opens
    d_close = datetime(2026, 10, 24, 21, tzinfo=UTC)
    daily_ev, late = f"{S}-26OCT2417", f"{S}-26OCT2518"
    d_settle = d_close + timedelta(seconds=150)
    daily = _ladder(daily_ev, d_close - timedelta(hours=25), close_ts=d_close,
                    yes="B80450", expval="80435.70", settle=d_settle)  # fmt: skip
    hourly = _ladder(late, d_close + timedelta(hours=24), yes="B80450", expval="80400.00",
                     rule="prior_anchor_band", band=1,
                     anchor=(daily_ev, "80435.70", _us(d_settle)), pulled=POP)  # fmt: skip
    candles = _minutes(late, d_close + timedelta(hours=24), POP)
    v = _view(markets=[*daily, *hourly], candles=candles)
    assert v.book.decisions == [] and v.census["dropped_event:no_prior"] == 1
    # and a daily 24 h after a daily is not a decision event at all
    nxt = _ladder(f"{S}-26OCT2517", d_close + timedelta(hours=-1), close_ts=d_close
                  + timedelta(hours=24), yes="B80450", expval="80435.70")  # fmt: skip
    assert _view(markets=[*daily, *nxt], candles=[]).census["excluded_event:not_hourly"] == 2


def test_a_gap_or_another_series_is_no_prior() -> None:
    # a gap: EV2 opens an hour after EV1 closes -> nothing closes at its open
    gap = [*MARKETS, *_ladder(EV2, OPEN1 + timedelta(hours=2), yes="B80450", expval="1")]
    g = _view(
        markets=gap, candles=[*CANDLES, *_minutes(EV2, OPEN1 + timedelta(hours=2), ("B80450",))]
    )
    assert {d.decision_id.split("@")[0] for d in g.book.decisions} == {EV1}
    assert g.census["dropped_event:no_prior"] == 2
    # another series' hourly closing at the open is not a prior
    eth = [m for m in MARKETS if m["event_ticker"] == EV1] + _ladder(
        "KXETH-26OCT2511", OPEN1 - timedelta(hours=1), yes="B80450", expval="80435.70",
        settle=OPEN1, series="KXETH")  # fmt: skip
    assert _view(markets=eth).book.decisions == []


# ── the store's selection provenance: only the outcome-blind writer's rows ──────


def _strip_stamp(markets, event: str | None = None) -> list[dict[str, Any]]:
    """Rows as written before the outcome-blind writer: no stamp columns at all."""
    keys = ("selection_rule", "selection_version", "rungs_band", "anchor_event",
            "anchor_value", "anchor_source", "anchor_public_ts")  # fmt: skip
    return [{k: v for k, v in m.items() if k not in keys}
            if event is None or m["event_ticker"] == event else m for m in markets]  # fmt: skip


def test_a_store_without_the_selection_stamp_yields_no_decision() -> None:
    # today's gmk store: outcome-selected candles (the YES rung always pulled, far rungs
    # not_near_money), and no stamp column at all
    legacy = [dict(m, candles_pulled=m["result"] == "yes" or m["ticker"].endswith("B80450"),
                   candle_skip_reason=None if m["result"] == "yes" else "not_near_money")
              for m in _strip_stamp(MARKETS)]  # fmt: skip
    v = _view(markets=legacy)
    assert v.book.decisions == [] and v.book.snapshots == {}
    # EVERY event is counted under the one reason, before any other check
    assert v.census["dropped_event:selection_not_outcome_blind"] == 2
    assert not [k for k, n in v.census.items()
                if n and k.startswith(("dropped_event:no", "excluded"))]  # fmt: skip
    assert v.census["events"] == 0


@pytest.mark.parametrize(
    "stamp",
    [{"selection_version": None}, {"selection_version": 1}, {"selection_version": "2"},
     {"selection_version": True}, {"selection_version": 3}, {"selection_rule": None},
     {"selection_rule": "outcome_selected_v1"}, {"selection_rule": "PRIOR_ANCHOR_BAND"}],
)  # fmt: skip
def test_a_legacy_or_unknown_stamp_drops_the_event(stamp) -> None:
    v = _view(markets=_restamp(MARKETS, EV1, **stamp))
    assert v.book.decisions == []
    assert v.census["dropped_event:selection_not_outcome_blind"] == 1
    # one event's missing stamp drops that event only
    assert _view(markets=_strip_stamp(MARKETS, EV1)).census[
        "dropped_event:selection_not_outcome_blind"] == 1  # fmt: skip
    # the prior's own stamp does not gate the event it anchors (its value is public)
    assert _view(markets=_strip_stamp(MARKETS, EV0)).book == _view().book


def test_rows_of_one_event_with_different_stamps_drop_it() -> None:
    one = [dict(m, rungs_band=2) if m["ticker"] == f"{EV1}-T80100" else m for m in MARKETS]
    v = _view(markets=one)
    assert v.book.decisions == [] and v.census["dropped_event:selection_mixed"] == 1


@pytest.mark.parametrize(
    ("fields", "reason"),
    [({"anchor_event": f"{S}-26OCT2510"}, "anchor_event_mismatch"),
     ({"anchor_event": None}, "anchor_event_mismatch"),
     ({"anchor_value": "80435.71"}, "anchor_value_mismatch"),
     ({"anchor_value": None}, "anchor_value_mismatch"),
     ({"anchor_value": "x"}, "anchor_value_mismatch"),
     ({"anchor_source": "prior_yes_rung"}, "anchor_source_not_settlement"),
     ({"anchor_source": "none"}, "anchor_source_not_settlement"),
     ({"anchor_source": None}, "anchor_source_not_settlement"),
     ({"anchor_public_ts": _us(SETTLE0 + timedelta(microseconds=1))},
      "anchor_public_ts_mismatch"),
     ({"anchor_public_ts": None}, "anchor_public_ts_mismatch"),
     ({"rungs_band": 2}, "rungs_band_mismatch"), ({"rungs_band": None}, "rungs_band_mismatch")],
)  # fmt: skip
def test_the_writers_anchor_and_band_must_be_the_views(fields, reason) -> None:
    v = _view(markets=_restamp(MARKETS, EV1, **fields))
    assert v.book.decisions == [] and v.census[f"dropped_event:{reason}"] == 1
    # the same digits are the same anchor; the same instant is the same public time
    same = _restamp(MARKETS, EV1, anchor_value="80435.7",
                    anchor_public_ts=SETTLE0.isoformat())  # fmt: skip
    assert _view(markets=same).book == _view().book


def test_an_in_population_rung_not_pulled_drops_the_event() -> None:
    # the writer's band, one rung short: the pulled set is not the view's population
    short = _pulled(MARKETS, EV1, ("B80350", "B80450"))
    v = _view(markets=short)
    assert v.book.decisions == [] and v.census["dropped_event:candles_not_pulled"] == 1
    # one rung more than the population is not the writer's selection either
    extra = _pulled(MARKETS, EV1, (*POP, "T80100"))
    v = _view(markets=extra)
    assert v.book.decisions == [] and v.census["dropped_event:pulled_set_mismatch"] == 1
    # a full-ladder pull with an in-population rung unpulled drops; an unpulled rung
    # OUTSIDE the population changes nothing
    full = _all_rungs(MARKETS)
    hole = [dict(m, candles_pulled=False) if m["ticker"] == f"{EV1}-B80550" else m
            for m in full]  # fmt: skip
    h = _view(markets=hole)
    assert h.book.decisions == [] and h.census["dropped_event:candles_not_pulled"] == 1
    far = [dict(m, candles_pulled=False) if m["ticker"] == f"{EV1}-B80650" else m
           for m in full]  # fmt: skip
    assert _view(markets=far).book == _view(markets=full).book
    # candles_pulled must be the bool True (a truthy junk value is not a pull)
    junk = [dict(m, candles_pulled=1) if m["ticker"] == f"{EV1}-B80450" else m for m in full]
    assert _view(markets=junk).census["dropped_event:candles_not_pulled"] == 1


def test_an_anchor_in_no_rung_drops_the_event() -> None:
    # 80199.995 is in the gap between B80150's cap 80199.99 and B80250's floor 80200
    gap = _restamp([dict(m, expiration_value="80199.995") if m["event_ticker"] == EV0 else m
                    for m in MARKETS], EV1, anchor_value="80199.995")  # fmt: skip
    v = _view(markets=_all_rungs(gap))
    assert v.book.decisions == [] and v.census["dropped_event:anchor_in_no_rung"] == 1
    # a value in a tail anchors on that tail: K=1 is the tail and its neighbour
    low = [dict(m, expiration_value="80050.00", result="yes" if m["ticker"].endswith("T80100")
                else "no") if m["event_ticker"] == EV0 else m for m in MARKETS]  # fmt: skip
    candles = _minutes(EV1, OPEN1, ("T80100", "B80150", "B80250"))
    assert _tickers(_view(markets=_all_rungs(low), candles=candles)) == {
        f"{EV1}-T80100",
        f"{EV1}-B80150",
    }


# ── outcomes ────────────────────────────────────────────────────────────────────


def test_outcomes_are_the_venue_verdict_and_absent_without_verdicts() -> None:
    assert _view().outcomes == {}
    verdicts = [{"ticker": f"{EV1}-B80550", "venue_result": "yes"},
                {"ticker": f"{EV1}-B80450", "venue_result": "NO"},
                {"ticker": f"{EV1}-B80350", "venue_result": ""}]  # fmt: skip
    v = _view(verdicts=verdicts)
    assert v.outcomes == {f"{EV1}-B80550": "YES", f"{EV1}-B80450": "NO"}
    assert v.census["unsettled_verdicts"] == 1
    assert v.book == _view().book
    with pytest.raises(SpecRefused, match="two venue results"):
        _view(verdicts=[*verdicts, {"ticker": f"{EV1}-B80550", "venue_result": "no"}])


def test_conflicting_or_unkeyed_rows_refuse() -> None:
    no_cluster = [dict(m, cluster_key=None) if m["event_ticker"] == EV1 else m for m in MARKETS]
    with pytest.raises(SpecRefused, match="cluster_key"):
        _view(markets=no_cluster)
    two_close = [dict(m, close_time="2026-10-25T16:01:00Z") if m["ticker"] == f"{EV1}-B80450"
                 else m for m in MARKETS]  # fmt: skip
    with pytest.raises(SpecRefused, match="close"):
        _view(markets=two_close)
    dup = [*MARKETS, dict(MARKETS[-1], event_ticker=EV2)]
    with pytest.raises(SpecRefused, match="two events"):
        _view(markets=dup)
    clash = [*CANDLES, dict(CANDLES[0], yes_bid_close_dollars="0.0100")]
    with pytest.raises(SpecRefused, match="two different candles"):
        _view(candles=clash)
    with pytest.raises(SpecRefused, match="cadence_s"):
        _view(cadence=7)


def test_the_view_does_not_depend_on_row_order() -> None:
    rng = random.Random(3)
    m, c = list(MARKETS), list(CANDLES)
    rng.shuffle(m)
    rng.shuffle(c)
    assert _view(markets=m, candles=c).book == _view().book


# ── one exposure unit per event ─────────────────────────────────────────────────


def _quotes_view(prices: dict[str, tuple[int, int]]) -> hunt_crypto.CryptoView:
    """One decision instant (15:15, the anchor's public time) with the given (bid, ask)
    per suffix."""
    t = PUBLIC1
    candles = [_candle(f"{EV1}-{s}", t, b, a) for s, (b, a) in prices.items()]
    return _view(candles=candles)


@pytest.mark.parametrize(
    ("mode", "side", "want"),
    [
        ("nearest_mid", "YES", "B80450"),  # mids 30, 49, 51: |49-50| = |51-50|: the ticker
        ("cheapest_ask", "YES", "B80350"),  # asks 32, 50, 52
        ("highest_ask", "YES", "B80550"),
        ("cheapest_ask", "NO", "B80550"),  # NO asks 100-bid: 72, 52, 50
        ("highest_ask", "NO", "B80350"),
    ],
)  # fmt: skip
def test_pick_one_takes_one_ticker_per_decision_deterministically(mode, side, want) -> None:
    v = _quotes_view({"B80350": (28, 32), "B80450": (48, 50), "B80550": (50, 52)})

    def buy_all(rows):
        return [(r.ticker, side, 1) for r in rows]

    (f,) = _run(v, buy_all, spec=_spec(mode))
    assert f.ticker == f"{EV1}-{want}" and f.side == side
    # order-blind: the rule emitting in reverse picks the same
    (g,) = _run(v, lambda rows: list(reversed(buy_all(rows))), spec=_spec(mode))
    assert g == f


@pytest.mark.parametrize("mode", ["nearest_mid", "cheapest_ask", "highest_ask"])
def test_a_pick_one_tie_breaks_on_the_lowest_ticker(mode) -> None:
    v = _quotes_view({"B80350": (40, 44), "B80450": (40, 44), "B80550": (40, 44)})
    (f,) = _run(v, spec=_spec(mode))
    assert f.ticker == f"{EV1}-B80350"
    (g,) = _run(v, lambda rows: list(reversed(_buy_all_yes(rows))), spec=_spec(mode))
    assert g.ticker == f"{EV1}-B80350"


def test_two_trades_on_one_event_are_impossible_the_first_decision_wins() -> None:
    v = _view()
    census: dict[str, int] = {}
    fills = _run(v, census=census)
    assert len(fills) == 1 and fills[0].decision_id == v.book.decisions[0].decision_id
    assert census["event_already_traded"] == len(v.book.decisions) - 1
    assert census["pick_one_dropped"] == len(v.book.decisions[0].tickers) - 1
    # the adapter alone, inside the harness's own run_rule, holds the same line
    rule = hunt_crypto.exposure_rule(_buy_all_yes, v.event_of, "nearest_mid", {})
    direct = hunt.run_rule(rule, v.book, quote_max_age_s=120, census={},
                           size_unverified=True, fill_at_trigger=True)  # fmt: skip
    assert direct == fills
    # a second run of the same adapter is a fresh run (not "already traded")
    assert hunt.run_rule(rule, v.book, quote_max_age_s=120, census={},
                         size_unverified=True, fill_at_trigger=True) == fills  # fmt: skip


def test_a_later_decision_trades_when_the_earlier_ones_trade_nothing() -> None:
    v = _view()
    late = v.book.decisions[4].decision_ts

    def only_late(rows):
        return [(r.ticker, "YES", 1) for r in rows if r.decision_ts >= late]

    (f,) = _run(v, only_late)
    assert f.decision_id == v.book.decisions[4].decision_id


def test_each_event_is_its_own_exposure_unit() -> None:
    markets = [*MARKETS, *_ladder(EV2, OPEN1 + timedelta(hours=1), yes="B80450", expval="1",
                                  settle=OPEN1 + timedelta(hours=2, seconds=150))]  # fmt: skip
    # (EV2 is the writer's full-ladder pull: its anchor is EV1's moved value below)
    markets = [dict(m, expiration_value="80550.10") if m["ticker"] == f"{EV1}-B80550" else m
               for m in markets]  # fmt: skip
    candles = [*CANDLES, *_minutes(EV2, OPEN1 + timedelta(hours=1), ("B80550",))]
    v = _view(markets=markets, candles=candles)
    fills = _run(v)
    assert sorted(f.ticker.rsplit("-", 1)[0] for f in fills) == [EV1, EV2]


def test_the_partition_belt_refuses_a_second_fill_on_one_event(monkeypatch) -> None:
    v = _view()
    monkeypatch.setattr(hunt_crypto, "exposure_rule", lambda rule, *a, **k: rule)
    with pytest.raises(SpecRefused, match="PARTITION_EXPOSURE"):
        _run(v)


def test_a_rule_bug_still_refuses_through_the_adapter() -> None:
    v = _view()
    with pytest.raises(SpecRefused, match="not shown"):
        _run(v, lambda rows: [("KXBTC-NOPE", "YES", 1)])
    with pytest.raises(SpecRefused, match="YES or NO"):
        _run(v, lambda rows: [(rows[0].ticker, "MAYBE", 1)])
    with pytest.raises(SpecRefused, match="None"):
        _run(v, lambda rows: None)


# ── the written view is what run_spec loads ─────────────────────────────────────


def _cli(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_written_view_is_what_run_spec_loads(tmp_path) -> None:
    v = _view(verdicts=[{"ticker": f"{EV1}-B80550", "venue_result": "yes"}])
    paths = hunt_crypto.write_view(v, tmp_path / "out", with_outcomes=True)
    run_spec = _cli("hunt_run_spec_crypto", "scripts/hunt/run_spec.py")
    book = run_spec.load_book(paths["decisions"], paths["snapshots"])
    assert book.decisions == v.book.decisions and book.snapshots == v.book.snapshots
    assert run_spec.load_outcomes(paths["outcomes"]) == v.outcomes
    blind = hunt_crypto.write_view(v, tmp_path / "blind")
    assert "outcomes" not in blind and not (tmp_path / "blind" / "outcomes.jsonl").exists()


def _ladder5() -> list[hunt_crypto.Rung]:
    from decimal import Decimal as D

    out = [hunt_crypto.Rung("T-L", "less", None, D("100"))]
    out += [hunt_crypto.Rung(f"T-B{lo}", "between", D(lo), D(lo) + D("99.99"))
            for lo in ("100", "200", "300")]  # fmt: skip
    return [*out, hunt_crypto.Rung("T-G", "greater", D("399.99"), None)]


@pytest.mark.parametrize(
    ("anchor", "k", "want"),
    [("250", 1, {"T-B100": -1, "T-B200": 0, "T-B300": 1}),
     ("250", 2, {"T-L": -2, "T-B100": -1, "T-B200": 0, "T-B300": 1, "T-G": 2}),
     ("50", 1, {"T-L": 0, "T-B100": 1}),  # clamped at the bottom of the ladder
     ("450", 1, {"T-B300": -1, "T-G": 0}),  # and at the top
     ("200", 0, {"T-B200": 0})],
)  # fmt: skip
def test_population_offsets_are_the_ladder_positions_from_the_anchor_rung(anchor, k, want) -> None:
    from decimal import Decimal

    rungs = list(reversed(_ladder5()))  # the input order does not matter
    got = hunt_crypto.population_offsets(rungs, Decimal(anchor), k)
    assert got == want
    assert hunt_crypto.population(rungs, Decimal(anchor), k) == frozenset(want)


def test_an_anchor_in_no_rung_has_no_offsets() -> None:
    from decimal import Decimal

    gap = [r for r in _ladder5() if r.ticker != "T-B200"]
    assert hunt_crypto.population_offsets(gap, Decimal("250"), 1) == "anchor_in_no_rung"
    assert hunt_crypto.population(gap, Decimal("250"), 1) == "anchor_in_no_rung"


def test_the_views_offsets_are_its_kept_populations() -> None:
    """offset_of has exactly the kept events' in-population tickers, 0 at the anchor rung."""
    view = _view()
    assert view.offset_of == {f"{EV1}-B80350": -1, f"{EV1}-B80450": 0, f"{EV1}-B80550": 1}
    assert set(view.offset_of) == {f"{EV1}-{s}" for s in POP}
