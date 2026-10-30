"""hunt_crypto_terms (R1-R3 reality contact) and the crypto terms card (crypto plan step 2).

Every event below is SYNTHETIC: invented ladders and invented settlement values. Only the
venue's rules TEXT and the structural fields (``custom_strike``, ``settlement_timer_seconds``,
``price_level_structure``) are the venue's, copied from the stored objects of KXBTC-26OCT2512 /
KXETH-26OCT2512 (closing 2026-10-25, outside the holdout), so the R3 pins are exercised on the
venue's own wording. No row comes from any committed crypto probe fixture.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt_crypto_terms as hct
from sibyl.research import hunt_packets as hp
from sibyl.research import hunt_spec as hs
from sibyl.research.hunt_crypto_split import load_crypto_split
from sibyl.research.hunt_packets import PacketIndex, PacketRefused

MAXD = "2026-10-28"
CLOSE = "2026-10-25T16:00:00Z"  # 12 PM EDT
EVENT = "KXBTC-26OCT2512"
_RS = (
    "Not all cryptocurrency price data is the same. While checking a source like Google or "
    "Coinbase may help guide your decision, the price used to determine this market is based on "
    "CF Benchmarks' corresponding Real Time Index (RTI). At the last minute before expiration, "
    "60 RTI prices are collected. The official and final value is the average of these prices."
)
_INDEX = {"KXBTC": "Bitcoin Real-Time Index (BRTI)", "KXETH": "Ethereum Real-Time Index (ERTI)"}


def _rp(series: str, st: str, floor: str | None, cap: str | None) -> str:
    where = {"between": f"between {floor}-{cap}", "less": f"below {cap}",
             "greater": f"above {floor}"}[st]  # fmt: skip
    return (
        f"If the simple average of the sixty seconds of CF Benchmarks' {_INDEX[series]} before "
        f"12 PM EDT is {where} at 12 PM EDT on Oct 25, 2026, then the market resolves to Yes."
    )


def _row(
    ticker: str,
    st: str,
    floor: str | None,
    cap: str | None,
    result: str,
    value: str,
    *,
    close: str = CLOSE,
    custom: bool = True,
) -> dict[str, Any]:
    series, event = ticker.split("-")[0], ticker.rsplit("-", 1)[0]
    m: dict[str, Any] = {
        "ticker": ticker, "event_ticker": event, "strike_type": st, "result": result,
        "expiration_value": value, "close_time": close,
        "rules_primary": _rp(series, st, floor, cap), "rules_secondary": _RS,
        "custom_strike": {"round_digits": "2"} if custom else None,
        "settlement_timer_seconds": 60, "price_level_structure": "linear_cent",
        "yes_sub_title": "synthetic",
    }  # fmt: skip
    if floor is not None:
        m["floor_strike"] = float(floor)
    if cap is not None:
        m["cap_strike"] = float(cap)
    return {
        "series": series, "event_ticker": event, "ticker": ticker, "strike_type": st,
        "floor_strike": floor, "cap_strike": cap, "result": result,
        "expiration_value": value, "close_time": close,
        "raw_json": json.dumps(m, sort_keys=True, separators=(",", ":")),
    }  # fmt: skip


def _ladder(value: str, *, event: str = EVENT, close: str = CLOSE, custom: bool = True,
            results: dict[str, str] | None = None) -> list[dict[str, Any]]:  # fmt: skip
    """A KXBTC-shaped partition: less <80000, ten $100 bands [80000, 80999.99], greater
    >80999.99. ``results`` overrides the venue result per ticker (default: the truth)."""
    v = Decimal(value)
    out = [_row(f"{event}-T80000", "less", None, "80000", "yes" if v < 80000 else "no", value,
                close=close, custom=custom)]  # fmt: skip
    for lo in range(80000, 81000, 100):
        cap = f"{lo + 99}.99"
        yes = Decimal(lo) <= v <= Decimal(cap)
        out.append(_row(f"{event}-B{lo + 50}", "between", str(lo), cap, "yes" if yes else "no",
                        value, close=close, custom=custom))  # fmt: skip
    out.append(_row(f"{event}-T80999.99", "greater", "80999.99", None,
                    "yes" if v > Decimal("80999.99") else "no", value, close=close,
                    custom=custom))  # fmt: skip
    for t, res in (results or {}).items():
        r = next(r for r in out if r["ticker"] == t)
        r["result"] = res
    return out


def _r1(rows: list[dict[str, Any]]) -> hct.CheckResult:
    return hct.check_r1(rows, max_close_date=MAXD)


def _yes(rows: list[dict[str, Any]]) -> list[str]:
    return [r["ticker"] for r in rows if r["result"] == "yes"]


# ---- R1: derived vs venue -------------------------------------------------------------------
def test_r1_passes_a_truthful_ladder() -> None:
    rows = _ladder("80532.45")
    assert _yes(rows) == [f"{EVENT}-B80550"]
    r = _r1(rows)
    assert r.passed and r.x_of_n == "1 of 1" and r.unit == "events"
    assert r.detail["rows_agree"] == "12 of 12"


@pytest.mark.parametrize(
    ("value", "yes"),
    [
        ("80500.00", "B80550"),  # between floor: inclusive
        ("80599.99", "B80550"),  # between cap: inclusive
        ("80000.00", "B80050"),  # less cap: strict (80000 is NOT below 80000)
        ("79999.99", "T80000"),  # just below the less cap
        ("80999.99", "B80950"),  # greater floor: strict (80999.99 is NOT above it)
        ("81000.00", "T80999.99"),  # just above the greater floor
    ],
)
def test_r1_accepts_the_venue_boundaries(value: str, yes: str) -> None:
    rows = _ladder(value)
    assert _yes(rows) == [f"{EVENT}-{yes}"]
    assert _r1(rows).passed


def test_r1_fails_a_flipped_result() -> None:
    rows = _ladder("80532.45", results={f"{EVENT}-B80550": "no", f"{EVENT}-B80650": "yes"})
    r = _r1(rows)
    assert not r.passed and r.x_of_n == "0 of 1"
    assert any("B80550: derived yes != venue no" in f for f in r.failures)


def test_r1_fails_a_venue_that_reads_less_as_at_or_below() -> None:
    # The world moves: the venue settles a value AT the less cap as YES on the tail.
    rows = _ladder("80000.00", results={f"{EVENT}-T80000": "yes", f"{EVENT}-B80050": "no"})
    r = _r1(rows)
    assert not r.passed and any("T80000: derived no != venue yes" in f for f in r.failures)


def test_r1_fails_a_venue_that_reads_greater_as_at_or_above() -> None:
    rows = _ladder("80999.99", results={f"{EVENT}-T80999.99": "yes", f"{EVENT}-B80950": "no"})
    assert not _r1(rows).passed


@pytest.mark.parametrize(("value", "rung"), [("80599.99", "B80550"), ("80500.00", "B80550")])
def test_r1_fails_a_venue_that_makes_a_band_bound_exclusive(value: str, rung: str) -> None:
    # Cap-exclusive (value AT the cap settles NO) and floor-exclusive: zero YES rungs.
    rows = _ladder(value, results={f"{EVENT}-{rung}": "no"})
    r = _r1(rows)
    assert not r.passed
    assert any(f"{rung}: derived yes != venue no" in f for f in r.failures)
    assert any("0 venue YES rungs" in f for f in r.failures)


@pytest.mark.parametrize("st", ["functional", "custom", "", None])
def test_r1_fails_closed_on_a_strike_type_outside_the_set(st: str | None) -> None:
    rows = _ladder("80532.45")
    rows[3]["strike_type"] = st
    r = _r1(rows)
    assert not r.passed and any("not in ['between', 'greater', 'less']" in f for f in r.failures)


def test_r1_fails_two_yes_rungs_even_when_every_rung_agrees() -> None:
    # An overlapping band: per-rung derived == venue everywhere, so only the
    # exactly-one-YES check can catch it.
    rows = _ladder("80532.45")
    rows.append(_row(f"{EVENT}-B80575", "between", "80500", "80649.99", "yes", "80532.45"))
    r = _r1(rows)
    assert r.detail["rows_agree"] == "13 of 13"
    assert not r.passed
    assert any("2 venue YES rungs" in f for f in r.failures)
    assert any("2 derived YES rungs" in f for f in r.failures)


def test_r1_fails_an_event_with_two_expiration_values_and_a_non_settled_result() -> None:
    rows = _ladder("80532.45")
    rows[0]["expiration_value"] = "80532.46"
    assert any("expiration_value not one number" in f for f in _r1(rows).failures)
    rows = _ladder("80532.45")
    rows[0]["result"] = ""
    assert any("is not yes/no" in f for f in _r1(rows).failures)


def test_r1_counts_events_and_nothing_checked_is_not_a_pass() -> None:
    rows = _ladder("80532.45") + _ladder("80100.00", event="KXBTC-26OCT2513",
                                         close="2026-10-25T17:00:00Z")  # fmt: skip
    rows[-2]["result"] = "yes"
    r = _r1(rows)
    assert r.x_of_n == "1 of 2" and not r.passed
    assert not _r1([]).passed and _r1([]).x_of_n == "0 of 0"


# ---- R2: backfill vs venue_determination ---------------------------------------------------
def _vd(
    rows: list[dict[str, Any]], *, fetched_at: str = "2026-10-25T17:00:00Z"
) -> list[dict[str, Any]]:
    return [
        {"determination_id": f"id-{i}", "requested_ticker": r["ticker"],
         "venue_result": r["result"], "venue_status": "finalized",
         "venue_expiration_value": r["expiration_value"], "fetched_at": fetched_at}
        for i, r in enumerate(rows)
    ]  # fmt: skip


def _r2(bf: list[dict[str, Any]], vd: list[dict[str, Any]]) -> hct.CheckResult:
    return hct.check_r2(bf, vd, max_close_date=MAXD)


def test_r2_passes_matching_sources_and_counts_one_sided_events() -> None:
    bf = _ladder("80532.45")
    other = _ladder("80100.00", event="KXBTC-26OCT2513", close="2026-10-25T17:00:00Z")
    r = _r2(bf + other, _vd(bf))
    assert r.passed and r.x_of_n == "1 of 1" and r.unit == "shared events"
    assert r.detail["backfill_only"] == 1 and r.detail["vd_only"] == 0


def test_r2_fails_a_yes_ticker_mismatch() -> None:
    bf = _ladder("80532.45")
    vd = _vd(bf)
    for v in vd:
        v["venue_result"] = "yes" if v["requested_ticker"].endswith("B80650") else "no"
    r = _r2(bf, vd)
    assert not r.passed and any("YES ticker" in f for f in r.failures)


def test_r2_fails_an_expiration_value_mismatch() -> None:
    bf = _ladder("80532.45")
    vd = _vd(bf)
    for v in vd:
        v["venue_expiration_value"] = "80532.44"
    r = _r2(bf, vd)
    assert not r.passed and any("expiration_value" in f for f in r.failures)
    assert not any("YES ticker" in f for f in r.failures)


def test_r2_reads_the_latest_venue_determination_row_per_ticker() -> None:
    bf = _ladder("80532.45")
    stale = _vd(bf, fetched_at="2026-10-25T16:30:00Z")
    for v in stale:
        v["venue_result"], v["venue_expiration_value"] = "", None
    assert _r2(bf, stale + _vd(bf)).passed
    assert not _r2(bf, _vd(bf) + [{**stale[0], "fetched_at": "2026-10-25T18:00:00Z"}]).passed


def test_r2_with_no_shared_event_is_not_a_pass() -> None:
    assert not _r2(_ladder("80532.45"), []).passed


# ---- R3: the rules template ----------------------------------------------------------------
def _with_market(row: dict[str, Any], **edit: Any) -> dict[str, Any]:
    m = json.loads(row["raw_json"])
    m.update(edit)
    return {**row, "raw_json": json.dumps(m, sort_keys=True, separators=(",", ":"))}


def _r3(rows: list[dict[str, Any]]) -> hct.CheckResult:
    return hct.check_r3(rows, max_close_date=MAXD)


def test_r3_passes_the_venue_text_with_and_without_custom_strike() -> None:
    for series in ("KXBTC", "KXETH"):
        event = f"{series}-26OCT2512"
        rows = _ladder("80532.45", event=event) + _ladder("80532.45", event=event, custom=False)
        r = _r3(rows)
        assert r.passed and r.x_of_n == f"{len(rows)} of {len(rows)}"


def _rp_edit(row: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    m = json.loads(row["raw_json"])
    assert old in m["rules_primary"]
    return _with_market(row, rules_primary=m["rules_primary"].replace(old, new))


@pytest.mark.parametrize(
    "edit",
    [
        # a new index name
        lambda r: _rp_edit(r, "(BRTI)", "(BRTI2)"),
        lambda r: _rp_edit(r, "CF Benchmarks' Bitcoin", "Coinbase Bitcoin"),
        # a new averaging window
        lambda r: _rp_edit(r, "sixty seconds", "thirty seconds"),
        lambda r: _rp_edit(r, "simple average", "time-weighted average"),
        lambda r: _with_market(r, rules_secondary=_RS.replace("60 RTI prices", "30 RTI prices")),
        lambda r: _with_market(r, settlement_timer_seconds=30),
        # a new rounding
        lambda r: _with_market(r, custom_strike={"round_digits": "3"}),
        lambda r: _rp_edit(r, "80599.99", "80599.999"),
        lambda r: {**r, "expiration_value": "80532.455"},
        # a comparator word that disagrees with the strike type
        lambda r: _rp_edit(r, "is between", "is at or between"),
    ],
)
def test_r3_fails_a_changed_index_window_or_rounding(edit: Any) -> None:
    rows = _ladder("80532.45")
    i = next(i for i, r in enumerate(rows) if r["ticker"].endswith("B80550"))
    rows[i] = edit(rows[i])
    r = _r3(rows)
    assert not r.passed and r.x == len(rows) - 1


def test_r3_fails_a_text_under_the_wrong_strike_type_and_an_unpinned_series() -> None:
    rows = _ladder("80532.45")
    rows[0]["strike_type"] = "greater"  # "below" text under a greater key
    assert not _r3(rows).passed
    rows = _ladder("80532.45")
    rows[0] = {**rows[0], "series": "KXSOL"}
    assert not _r3(rows).passed


def test_r3_passes_a_changed_number_date_hour_or_ticker_only() -> None:
    rows = _ladder("80532.45")
    i = next(i for i, r in enumerate(rows) if r["ticker"].endswith("B80550"))
    rows[i] = _rp_edit(rows[i], "80500-80599.99", "123400-123499.99")
    rows[i] = _rp_edit(rows[i], "Oct 25, 2026", "Nov 3, 2027")
    rows[i] = _rp_edit(rows[i], "before 12 PM EDT", "before 3 AM EST")
    rows[i] = _rp_edit(rows[i], "at 12 PM EDT", "at 3 AM EST")
    other = _ladder("81000.00", event="KXBTC-26OCT2604", close="2026-10-26T08:00:00Z")
    assert _r3(rows + other).passed


def test_r3_masks_a_ticker_token_in_the_text() -> None:
    row = _ladder("80532.45")[0]
    a = _with_market(row, rules_secondary=_RS + " Ref KXBTC-26OCT2512-T80000.")
    b = _with_market(row, rules_secondary=_RS + " Ref KXETH-27JAN0101-B1607.")
    assert hct.template_sha256(json.loads(a["raw_json"])) == hct.template_sha256(
        json.loads(b["raw_json"])
    )


def test_the_pins_are_two_per_series_and_strike_type() -> None:
    assert set(hct.RULES_TEMPLATE_SHA256) == {(s, t) for s in hct.SERIES for t in hct.STRIKE_TYPES}
    assert all(len(v) == 2 for v in hct.RULES_TEMPLATE_SHA256.values())


# ---- max_close_date: refused, never filtered (both sides of the bound) ----------------------
def test_every_check_refuses_a_row_after_max_close_date_and_accepts_one_on_it() -> None:
    rows = _ladder("80532.45")
    vd = _vd(rows)
    for fn in (
        lambda d: hct.check_r1(rows, max_close_date=d),
        lambda d: hct.check_r2(rows, vd, max_close_date=d),
        lambda d: hct.check_r3(rows, max_close_date=d),
        lambda d: hct.term_items(rows, max_close_date=d),
        lambda d: hct.reality_contact(rows, vd, max_close_date=d),
    ):
        assert fn("2026-10-25") is not None  # closes ON the bound: accepted
        with pytest.raises(hct.RealityRefused) as exc:
            fn("2026-10-24")
        assert exc.value.code == "ROW_AFTER_MAX_CLOSE_DATE"


def test_the_close_date_is_the_et_date_of_the_venue_close() -> None:
    # 2026-10-26T03:00Z is 23:00 EDT on 10-25: an ET 10-25 row.
    rows = _ladder("80532.45", event="KXBTC-26OCT2523", close="2026-10-26T03:00:00Z")
    assert hct.check_r1(rows, max_close_date="2026-10-25").passed


def test_a_venue_determination_row_is_dated_by_its_ticker() -> None:
    bf = _ladder("80532.45")
    late = _vd(_ladder("80532.45", event="KXBTC-26OCT2912", close="2026-10-29T16:00:00Z"))
    with pytest.raises(hct.RealityRefused) as exc:
        hct.check_r2(bf, late, max_close_date=MAXD)
    assert exc.value.code == "ROW_AFTER_MAX_CLOSE_DATE"
    with pytest.raises(hct.RealityRefused) as exc:
        hct.check_r2(bf, [{**late[0], "requested_ticker": "KXBTC-NOTADATE-B1"}],
                     max_close_date=MAXD)  # fmt: skip
    assert exc.value.code == "ROW_UNDATED"


@pytest.mark.parametrize("bad", [None, "", "2026-10-28T00:00:00Z", "28/10/2026"])
def test_max_close_date_is_required(bad: Any) -> None:
    with pytest.raises(hct.RealityRefused) as exc:
        hct.check_r1(_ladder("80532.45"), max_close_date=bad)
    assert exc.value.code == "BAD_MAX_CLOSE_DATE"


def test_an_undated_backfill_row_is_refused() -> None:
    rows = _ladder("80532.45")
    rows[0]["close_time"] = None
    with pytest.raises(hct.RealityRefused) as exc:
        _r1(rows)
    assert exc.value.code == "ROW_UNDATED"


# ---- the crypto terms card -----------------------------------------------------------------
TE = "2026-10-26"
#: The end of TE's ET civil day (tau's ruling on #2736 minor a; EDT: 04:00Z). Was 00:00Z,
#: which a crypto card now refuses (AS_OF_BEFORE_ET_DAY_END).
AS_OF = "2026-10-27T04:00:00Z"


def _all_rows() -> list[dict[str, Any]]:
    eth = [
        _row("KXETH-26OCT2512-T2000", "less", None, "2000", "no", "2341.51"),
        _row("KXETH-26OCT2512-B2342", "between", "2340", "2344.99", "yes", "2341.51"),
        _row("KXETH-26OCT2512-T3094.99", "greater", "3094.99", None, "no", "2341.51"),
    ]
    daily = _ladder("80532.45", event="KXBTC-26OCT2617", close="2026-10-26T21:00:00Z")
    return _ladder("80532.45") + eth + daily


def _passing_reality(rows: list[dict[str, Any]]) -> list[hct.CheckResult]:
    out = hct.reality_contact(rows, _vd(rows), max_close_date=TE)
    assert all(r.passed for r in out), [r.to_json() for r in out]
    return out


def test_crypto_terms_quote_the_venue_and_carry_train_dates() -> None:
    terms = hp.build_crypto_terms("w", _all_rows(), train_end=TE)
    keys = [(t.values["series"], t.values["key"]) for t in terms]
    assert keys == [
        ("KXBTC", "source"), ("KXBTC", "rounding"), ("KXBTC", "strike_between"),
        ("KXBTC", "strike_less"), ("KXBTC", "strike_greater"),
        ("KXETH", "source"), ("KXETH", "rounding"), ("KXETH", "strike_between"),
        ("KXETH", "strike_less"), ("KXETH", "strike_greater"), ("*ALL", "calendar"),
    ]  # fmt: skip
    assert [t.id for t in terms] == [f"T{i:03d}" for i in range(1, 12)]
    by = {(t.values["series"], t.values["key"]): t for t in terms}
    assert "(BRTI)" in str(by[("KXBTC", "source")].values["quote"])
    assert "60 RTI prices" in str(by[("KXBTC", "source")].values["quote_secondary"])
    assert "(ERTI)" in by[("KXETH", "source")].text
    assert "round_digits=2" in by[("KXBTC", "rounding")].text
    assert "value < cap_strike (strict)" in by[("KXBTC", "strike_less")].text
    assert "value > floor_strike (strict)" in by[("KXBTC", "strike_greater")].text
    assert "floor_strike <= value <= cap_strike (closed" in by[("KXBTC", "strike_between")].text
    cal = by[("*ALL", "calendar")]
    assert cal.values["n"] == 3 and cal.values["n_daily_slot"] == 1
    assert "HOURLY events only: 2 of 3" in cal.text
    assert all(t.values["td_last"] <= TE for t in terms)


def test_crypto_terms_refuse_a_row_after_train_end() -> None:
    with pytest.raises(PacketRefused) as exc:
        hp.build_crypto_terms("w", _all_rows(), train_end="2026-10-25")
    assert exc.value.args and "ROW_AFTER_TRAIN_END" in str(exc.value)


#: The venue fee read (scripts/hunt/crypto_series_fees.py's whole file) as the venue answered
#: 2026-10-29 (GET /series/<S> fee fields; /series/fee_changes ... show_historical=true: []),
#: stamped 6 h before the card's AS_OF.
FEE: dict[str, Any] = {
    "retrieved_at": "2026-10-26T18:00:00.000000Z",
    "series": {
        "KXBTC": {"fee_type": "quadratic", "fee_multiplier": 1,
                  "last_updated_ts": "2026-10-21T18:20:53.72692Z"},
        "KXETH": {"fee_type": "quadratic", "fee_multiplier": 1,
                  "last_updated_ts": "2026-10-21T18:21:09.210479Z"},
    },
    "fee_changes": {"KXBTC": [], "KXETH": []},
}  # fmt: skip


def _fee(**over: Any) -> dict[str, Any]:
    import copy

    fee = copy.deepcopy(FEE)
    fee.update(over)
    return fee


def test_the_crypto_card_lifts_the_fee_gate_when_r1_to_r3_pass_and_the_fee_read_is_clean() -> None:
    """The venue-declared fee terms are verified (the card's note, built from THIS read) and the
    0.07 coefficient by every readable archived fee schedule from 2024-11-07 (a static note);
    nothing is always depended on any more, so the card is rules_primary (tau 2026-10-29)."""
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    card = hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=_passing_reality(rows), fee=FEE)
    assert card["status"] == "rules_primary"
    assert hp._CRYPTO_ALWAYS_DEPENDED == ()
    assert not any("coefficient" in u for u in card["unverified_items"])
    (note,) = [n for n in card["notes"] if n.startswith("Fee type and multiplier: VERIFIED")]
    assert FEE["retrieved_at"] in note and "KXBTC quadratic x 1 (0 fee changes" in note
    (coeff,) = [n for n in card["notes"] if n.startswith("Base taker coefficient 0.07: VERIFIED")]
    assert "VERIFIED from 2024-11-07" in coeff and hp.CRYPTO_FEE_HISTORY_SHA256 in coeff
    (gap,) = [n for n in card["notes"] if n.startswith("Disclosed: TRAIN's first 13 days")]
    assert "2024-10-25..2024-11-06" in gap
    assert card["fee_read"] == {k: FEE[k] for k in ("retrieved_at", "series", "fee_changes")}
    assert hp.crypto_terms_problems(terms, _passing_reality(rows), FEE, AS_OF) == []
    assert [r["x_of_n"] for r in card["reality"]] == ["3 of 3", "3 of 3", "27 of 27"]
    hp.assert_cards_train_only(
        {"data_card": {"inputs": {"max_cluster_date": None}, "coverage": [], "facts": []},
         "terms_card": card, "anomalies": {"anomalies": []}}, TE,
    )  # fmt: skip


def test_without_a_clean_fee_read_or_reality_the_card_stays_unverified() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    reality = _passing_reality(rows)
    assert hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=reality, fee=None)[
        "status"] == hp.TERMS_UNVERIFIED  # fmt: skip
    assert hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=reality[:2], fee=FEE)[
        "status"] == hp.TERMS_UNVERIFIED  # fmt: skip


_HISTORY = json.loads(
    (Path(__file__).resolve().parents[3] / "configs/hunt/kalshi_fee_schedule_history.json")
    .read_text("utf-8")
)  # fmt: skip


def test_the_schedule_list_is_the_committed_manifests_readable_captures() -> None:
    """The record (tau's Wayback CDX pull, re-read 2026-10-29; the PDFs are not committed): the
    card's list is exactly its readable captures, each carrying the 0.07 taker formula."""
    readable = [r for r in _HISTORY["schedules"] if r["readable"]]
    assert [(r["capture"], r["effective"], r["sha256"][:12]) for r in readable] == list(
        hp.CRYPTO_FEE_SCHEDULES
    )
    assert len(readable) == 16 and len(_HISTORY["schedules"]) == 19
    assert {r["taker_formula"] for r in readable} == {
        "fees = round up(0.07 x C x P x (1-P))", "fees = round up(M x 0.07 x C x P x (1-P))"}  # fmt: skip
    assert [r["capture"][:10] for r in _HISTORY["schedules"] if not r["readable"]] == [
        "2023-12-02", "2024-11-05", "2024-11-10"]  # fmt: skip
    assert hp.CRYPTO_FEE_VERIFIED_FROM.isoformat() == readable[0]["capture"][:10] == "2024-11-07"
    assert (
        readable[-1]["sha256"]
        == hp.CRYPTO_FEE_SCHEDULE_SHA256
        == ("c326a69f596a11e8f8be2620402d39a8d4823920c21cc97c93a114d862699601")
    )
    rounding = [r["round_up"] for r in readable]
    assert set(rounding[:-1]) == {"round up = rounds to the next cent"}
    assert rounding[-1] == (
        "round up = rounds up such that the fee + positionCost is rounded to a centicent"
    )


def test_the_coefficient_note_quotes_the_fee_schedules_verbatim() -> None:
    """A reworded note is a re-read, not an edit."""
    from fractions import Fraction

    note = hp._CRYPTO_FEE_COEFF_NOTE
    for quote in (
        "fees = round up(0.07 x C x P x (1-P))",
        "fees = round up(M x 0.07 x C x P x (1-P))",
        "M = the multiplier for each contract (default is 1 unless otherwise indicated)",
        "round up = rounds to the next cent",
        "round up = rounds up such that the fee + positionCost is rounded to a centicent",
        "fees = round up(M x 0.0175 x C x P x (1-P))",
        "M = the multiplier for each contract (default is 0 unless otherwise indicated)",
        "fees = round up(0.0025 x C)",
    ):
        assert f'"{quote}"' in note, quote
    # cited by REFERENCE: the manifest and its sha, never a capture's date (tau, #2758)
    assert "configs/hunt/kalshi_fee_schedule_history.json" in note
    assert hp.CRYPTO_FEE_HISTORY_SHA256 in note and "16 readable captures" in note
    for c, e, _ in hp.CRYPTO_FEE_SCHEDULES:
        assert c not in note and (e is None or e not in note), (c, e)
    assert hp.CRYPTO_FEE_BASE_COEFFICIENT == Fraction(7, 100)


def test_the_fee_history_sha_on_the_card_is_the_committed_manifests() -> None:
    raw = Path(__file__).resolve().parents[3] / "configs/hunt/kalshi_fee_schedule_history.json"
    assert hashlib.sha256(raw.read_bytes()).hexdigest() == hp.CRYPTO_FEE_HISTORY_SHA256


def test_the_full_crypto_terms_card_names_no_holdout_date() -> None:
    """CRYPTO_HOLDOUT_STEERING (#2758) refuses a generator-visible text naming a holdout date:
    the whole card, every note and term included, is scanned as the generator would read it."""
    from sibyl.research import hunt_crypto_steering as st
    from sibyl.research.hunt_crypto_split import load_crypto_split

    split = load_crypto_split()
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    card = hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=_passing_reality(rows), fee=FEE)
    found = st.steering_findings(json.dumps(card), split.holdout_start, split.holdout_end)
    assert found == []
    assert any(n.startswith("Base taker coefficient 0.07") for n in card["notes"])
    assert any("1,206 of 1,206 events" in n for n in card["notes"])  # the provenance is there


@pytest.mark.parametrize(
    ("price_c", "count", "fee_c"),
    [(1, 1, 1), (1, 100, 7), (5, 1, 1), (5, 100, 34), (10, 1, 1), (10, 100, 63),
     (15, 100, 90), (50, 1, 2), (50, 100, 175), (55, 100, 174), (95, 100, 34), (99, 1, 1),
     (99, 100, 7)],
)  # fmt: skip
def test_the_fee_schedules_general_table_is_what_kalshi_fee_cents_charges(
    price_c: int, count: int, fee_c: int
) -> None:
    """The PDF's General Trading Fees Table (pp. 4-5), as read 2026-10-29: e.g. $0.05 x 100
    -> $0.34 (0.3325 rounded up), $0.50 x 1 -> $0.02, $0.50 x 100 -> $1.75."""
    from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

    assert kalshi_fee_cents(price_c, count) == fee_c


def test_the_crypto_card_names_a_failing_or_missing_reality_check() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    bad = _all_rows()
    bad[1]["result"] = "yes"  # two YES rungs in the KXBTC 12:00 event
    reality = hct.reality_contact(bad, _vd(rows), max_close_date=TE)
    problems = hp.crypto_terms_problems(terms, reality, FEE, AS_OF)
    assert any(
        p.startswith("[UNVERIFIED] reality contact R1 failed: 2 of 3 events") for p in problems
    )
    assert any(p.startswith("[UNVERIFIED] reality contact R2 failed") for p in problems)
    missing = hp.crypto_terms_problems(terms, None, FEE, AS_OF)
    assert {p for p in missing if "was not run" in p} == {
        f"[UNVERIFIED] reality contact {c} was not run" for c in ("R1", "R2", "R3")
    }
    assert "[UNVERIFIED] no crypto venue terms were read" in hp.crypto_terms_problems(
        [], None, FEE, AS_OF
    )


# ---- Fold 1: the card's reality is tied to its train_end ------------------------------------
_TE_PLUS_1 = "2026-10-27"


def _scan(card: dict[str, Any]) -> None:
    hp.assert_cards_train_only(
        {"data_card": {"inputs": {"max_cluster_date": None}, "coverage": [], "facts": []},
         "terms_card": card, "anomalies": {"anomalies": []}}, TE,
    )  # fmt: skip


def _refused(fn: Any, code: str) -> str:
    with pytest.raises(PacketRefused) as exc:
        fn()
    assert str(exc.value).startswith(f"{code}:"), str(exc.value)
    return str(exc.value)


def test_check_results_record_their_max_close_date_and_n() -> None:
    out = hct.reality_contact(_all_rows(), _vd(_all_rows()), max_close_date=TE)
    assert [(r.check, r.max_close_date, r.n) for r in out] == [
        ("R1", TE, 3), ("R2", TE, 3), ("R3", TE, 27)
    ]  # fmt: skip
    assert [(j["max_close_date"], j["n"]) for j in (r.to_json() for r in out)] == [
        (TE, 3), (TE, 3), (TE, 27)
    ]  # fmt: skip


def test_the_reviewers_probe_a_card_refuses_reality_run_past_its_train_end() -> None:
    # The review's probe: terms closing by train_end, reality over rows that include a later
    # event's venue verdicts (cap 10-28). The card must not carry those failure strings.
    rows = _all_rows()
    later = _ladder("80632.45", event="KXBTC-26OCT2712", close="2026-10-27T16:00:00Z",
                    results={"KXBTC-26OCT2712-B80650": "no",
                             "KXBTC-26OCT2712-B80550": "yes"})  # fmt: skip
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    reality = hct.reality_contact(rows + later, _vd(rows + later), max_close_date=MAXD)
    assert any("KXBTC-26OCT2712" in f for f in reality[0].failures)
    msg = _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=reality),
                   "REALITY_AFTER_TRAIN_END")  # fmt: skip
    assert "R1" in msg and MAXD in msg and "KXBTC-26OCT2712" not in msg


def test_a_card_accepts_reality_at_train_end_and_refuses_train_end_plus_one_day() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    at_te = hct.reality_contact(rows, _vd(rows), max_close_date=TE)
    card = hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=at_te)
    assert [r["max_close_date"] for r in card["reality"]] == [TE, TE, TE]
    _scan(card)
    # Same rows (none closes after TE), cap one day later: the cap is what the card can see.
    plus1 = hct.reality_contact(rows, _vd(rows), max_close_date=_TE_PLUS_1)
    assert all(r.passed for r in plus1)
    for i in range(3):
        mixed = [*at_te[:i], plus1[i], *at_te[i + 1 :]]
        msg = _refused(lambda m=mixed: hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=m),
                       "REALITY_AFTER_TRAIN_END")  # fmt: skip
        assert f"R{i + 1}" in msg


def test_assert_cards_train_only_inspects_reality_on_both_sides_of_train_end() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    card = hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=_passing_reality(rows))
    _scan(card)  # == train_end: accepted
    for i in range(3):
        late = copy.deepcopy(card)
        late["reality"][i]["max_close_date"] = _TE_PLUS_1
        msg = _refused(lambda c=late: _scan(c), "ROW_AFTER_TRAIN_END")
        assert f"terms_card.reality[{i}]" in msg
        undated = copy.deepcopy(card)
        del undated["reality"][i]["max_close_date"]
        _refused(lambda c=undated: _scan(c), "ROW_UNDATED")
        nulled = copy.deepcopy(card)
        nulled["reality"][i]["max_close_date"] = None
        _refused(lambda c=nulled: _scan(c), "ROW_UNDATED")


def test_a_card_refuses_an_empty_check_and_a_check_without_a_max_close_date() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    ok = _passing_reality(rows)
    empty = hct.CheckResult("R2", 0, 0, "shared events", max_close_date=TE)
    _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms,
                                   reality=[ok[0], empty, ok[2]]), "REALITY_EMPTY")  # fmt: skip
    one = hct.CheckResult(
        "R2", 1, 1, "shared events", max_close_date=TE, rows_sha256=ok[1].rows_sha256
    )  # the same row set (step 1b)
    card = hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=[ok[0], one, ok[2]])
    assert card["reality"][1]["x_of_n"] == "1 of 1"  # N == 1 is accepted
    undated = hct.CheckResult("R1", 3, 3, "events")
    _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms,
                                   reality=[undated, *ok[1:]]), "REALITY_UNDATED")  # fmt: skip
    bad = hct.CheckResult("R1", 3, 3, "events", max_close_date="2026-10-26T00:00:00Z")
    _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms,
                                   reality=[bad, *ok[1:]]), "REALITY_UNDATED")  # fmt: skip


def test_a_crypto_spec_is_refused_at_hunt_spec_today() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    card = hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=_passing_reality(rows))
    on_disk = json.loads(hp.canonical_json(card))
    idx = PacketIndex()
    idx.facts = {("crypto", t.id): t for t in terms}
    idx.terms_unverified = {"crypto": hp.card_is_unverified(on_disk)}
    spec = {"spec_version": hs.SPEC_VERSION, "domain": "crypto", "signal": {},
            "venue_terms_checked": ["T001"]}  # fmt: skip
    problems = hs._identity_problems(spec, "crypto", idx)
    assert "VENUE_TERMS_UNVERIFIED:the 'crypto' terms card is [UNVERIFIED]" in problems
    # Control: the same index with the card's gate bit lifted no longer refuses on it.
    idx.terms_unverified = {"crypto": False}
    assert not any("terms card" in p for p in hs._identity_problems(spec, "crypto", idx))


def test_crypto_is_a_terms_domain_but_not_a_packet_domain() -> None:
    assert "crypto" not in hp.PACKET_DOMAINS and "crypto" in hp.TERMS_DOMAINS
    with pytest.raises(PacketRefused):
        hp.build_facts("crypto", "w", [])
    with pytest.raises(PacketRefused):
        hp.terms_card("economics", "w", TE, AS_OF, [])
    with pytest.raises(PacketRefused):
        hp.terms_card("weather", "w", TE, AS_OF, [], reality=[])


# ---- the weather and NFL cards are byte-identical to origin/main 9d1cf68b3 ----------------
_WX_ROW = {
    "series": "KXHIGHCHI", "n": 28, "td_first": "2026-08-14", "td_last": "2026-10-18",
    "ex_ticker": "KXHIGHCHI-26AUG14-B70.5", "geom": "between", "src": "TWC",
    "station_code": "CLIMDW",
    "template": "If the highest temperature recorded at Chicago (CLIMDW) ... between #-#°",
    "example_text": "If the highest temperature ... between 70-71° ...",
}  # fmt: skip


def _sha(card: dict[str, Any]) -> str:
    return hashlib.sha256(hp.canonical_json(card).encode()).hexdigest()


def test_weather_and_nfl_cards_are_byte_identical_to_before() -> None:
    # Pins computed on origin/main 9d1cf68b3, before this change (PR body).
    te, as_of = "2026-10-18", "2026-10-19T17:00:00Z"
    terms = hp.build_terms("weather", "w", [copy.deepcopy(_WX_ROW)], train_end=te)
    assert _sha(hp.terms_card("weather", "w", te, as_of, terms)) == (
        "9a8020be47c4f0c321eb37a3b472a1ee6271a0e9c78bebcbc14fbc01d2779151"
    )
    assert _sha(hp.terms_card("weather", "w", te, as_of, [])) == (
        "4ece01e486bc8cf6d2c61db0a5d726c1d293892cf1f60fd5541e3aca433cf792"
    )
    assert _sha(hp.terms_card("nfl", "w", te, as_of, [])) == (
        "168d4cb3d52ee88044e17e656f92678d30f7618f7a52276ffcc5fbc056cab1e1"
    )


# ---- step 1b (F): the crypto card's as_of covers train_end's whole ET day ------------------
def test_the_as_of_floor_is_the_end_of_train_ends_et_day() -> None:
    assert hp.crypto_as_of_floor(TE) == datetime(2026, 10, 27, 4, 0, tzinfo=UTC)  # EDT
    assert hp.crypto_as_of_floor("2026-11-05") == datetime(2026, 11, 6, 5, 0, tzinfo=UTC)  # EST
    # an event at 23:00 ET on train_end closes 03:00Z the next day: covered
    assert datetime(2026, 10, 27, 3, 0, tzinfo=UTC) < hp.crypto_as_of_floor(TE)


def test_exactly_the_floor_is_accepted_and_one_microsecond_earlier_refused() -> None:
    floor = hp.crypto_as_of_floor(TE)
    assert hp.check_crypto_as_of(TE, floor) == floor
    _refused(lambda: hp.check_crypto_as_of(TE, floor - timedelta(microseconds=1)),
             "AS_OF_BEFORE_ET_DAY_END")  # fmt: skip
    assert hp.check_crypto_as_of(TE, "2026-10-27T04:00:00Z") == floor
    _refused(lambda: hp.check_crypto_as_of(TE, "2026-10-27T03:59:59Z"), "AS_OF_BEFORE_ET_DAY_END")
    _refused(lambda: hp.check_crypto_as_of(TE, datetime(2026, 10, 27, 4, 0)), "BAD_AS_OF")


def test_the_crypto_card_refuses_an_as_of_inside_train_ends_et_day() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    reality = _passing_reality(rows)
    for early in ("2026-10-27T00:00:00Z", "2026-10-27T03:59:59Z"):  # UTC-next-day, ET-same-day
        _refused(lambda e=early: hp.terms_card("crypto", "w", TE, e, terms, reality=reality),
                 "AS_OF_BEFORE_ET_DAY_END")  # fmt: skip
    assert hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=reality)["as_of"] == AS_OF


def test_the_weather_card_keeps_its_utc_as_of_rule() -> None:
    """Must-survive control: the ET rule is crypto's only."""
    card = hp.terms_card("weather", "w", TE, "2026-10-27T00:00:00Z", [])
    assert card["as_of"] == "2026-10-27T00:00:00Z"


# ---- step 1b (G): R1-R3 checked the terms' row set ------------------------------------------
def test_each_check_records_the_sha_of_the_rows_it_checked() -> None:
    rows = _all_rows()
    want = hct.rows_sha256(rows)
    r1, r2, r3 = hct.reality_contact(rows, _vd(rows), max_close_date=TE)
    assert r1.rows_sha256 == r2.rows_sha256 == r3.rows_sha256 == want
    assert r2.vd_rows_sha256 == hct.rows_sha256(_vd(rows), "requested_ticker",
                                                hct.VD_ROWSET_FIELDS)  # fmt: skip
    assert r1.to_json()["rows_sha256"] == want and r1.to_json()["vd_rows_sha256"] is None
    assert hct.rows_sha256(rows) == hct.rows_sha256(list(reversed(rows)))  # sorted: order-blind
    assert hct.rows_sha256(rows[1:]) != want


def test_the_card_records_its_terms_row_set_and_accepts_the_same_rows() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    assert {t.values["rows_sha256"] for t in terms} == {hct.rows_sha256(rows)}
    card = hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=_passing_reality(rows))
    assert card["terms_rows_sha256"] == hct.rows_sha256(rows)
    assert [r["rows_sha256"] for r in card["reality"]] == [hct.rows_sha256(rows)] * 3


@pytest.mark.parametrize("which", [0, 1, 2])
def test_the_card_refuses_a_check_over_another_row_set(which: int) -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    ok = _passing_reality(rows)
    other = hct.reality_contact(rows[:-3], _vd(rows[:-3]), max_close_date=TE)  # passes too
    assert all(r.passed for r in other)
    mixed = [*ok[:which], other[which], *ok[which + 1 :]]
    _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=mixed),
             "REALITY_ROWSET_MISMATCH")  # fmt: skip
    unrecorded = [*ok[:which], dataclasses.replace(ok[which], rows_sha256=None),
                  *ok[which + 1 :]]  # fmt: skip
    _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=unrecorded),
             "REALITY_ROWSET_MISMATCH")  # fmt: skip


def test_the_card_refuses_terms_over_another_row_set_than_r1_to_r3() -> None:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows[:-3], train_end=TE)
    _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms,
                                   reality=_passing_reality(rows)), "REALITY_ROWSET_MISMATCH")  # fmt: skip


def _bump(row: dict[str, Any], field: str) -> Any:
    """A one-character change to ``row[field]`` that keeps the row buildable (an absent or
    non-text field is added / replaced: its presence is bound too)."""
    v = row.get(field)
    if field == "close_time":
        return str(v).replace(":00Z", ":01Z")
    if field == "split_sha256":  # absent -> the committed split's own sha (passes the guard)
        return load_crypto_split().sha256
    if field == "raw_json":  # its rules_primary: CF Benchmarks -> CG Benchmarks
        return str(v).replace("CF Benchmarks", "CG Benchmarks", 1)
    if isinstance(v, str) and v:
        return v[:-1] + ("1" if v[-1] != "1" else "2")
    return "x"


#: tau 10-29 MAJOR 2: every field R1-R3 and the terms read (the module's one constant).
_BOUND = sorted(hct.ROWSET_FIELDS)


def test_the_bound_fields_are_what_r1_r3_and_the_terms_read() -> None:
    assert set(_BOUND) == {
        "ticker", "event_ticker", "series", "strike_type", "result", "expiration_value",
        "floor_strike", "cap_strike", "close_time", "requested_ticker", "raw_json",
        "rules_primary", "rules_secondary", "custom_strike", "settlement_timer_seconds",
        "price_level_structure", "yes_sub_title", "split_sha256",
    }  # fmt: skip


@pytest.mark.parametrize("field", _BOUND)
def test_one_changed_bound_field_between_terms_and_reality_refuses(field: str) -> None:
    rows = _all_rows()
    altered = copy.deepcopy(rows)
    altered[1][field] = _bump(altered[1], field)  # a between rung: floor and cap present
    assert altered[1] != rows[1]
    assert hct.rows_sha256(altered) != hct.rows_sha256(rows)
    terms = hp.build_crypto_terms("w", altered, train_end=TE)
    _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms,
                                   reality=_passing_reality(rows)), "REALITY_ROWSET_MISMATCH")  # fmt: skip


def test_the_reviewers_index_swap_refuses() -> None:
    """tau's probe: CF Benchmarks -> Coinbase spot in every rules text, terms built from
    the altered rows, reality from the original rows: REALITY_ROWSET_MISMATCH."""
    rows = _all_rows()
    altered = [{**r, "raw_json": r["raw_json"].replace("CF Benchmarks'", "Coinbase spot")}
               for r in rows]  # fmt: skip
    terms = hp.build_crypto_terms("w", altered, train_end=TE)
    assert any("Coinbase spot" in str(t.values.get("quote")) for t in terms)
    _refused(lambda: hp.terms_card("crypto", "w", TE, AS_OF, terms,
                                   reality=_passing_reality(rows)), "REALITY_ROWSET_MISMATCH")  # fmt: skip


def test_an_unbound_field_change_does_not_refuse() -> None:
    """Must-survive control: a field no check and no term reads is not bound."""
    rows = _all_rows()
    altered = [{**r, "volume": 7, "last_price": 41} for r in rows]
    assert hct.rows_sha256(altered) == hct.rows_sha256(rows)
    terms = hp.build_crypto_terms("w", altered, train_end=TE)
    card = hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=_passing_reality(rows))
    assert card["terms_rows_sha256"] == hct.rows_sha256(rows)


# ---- step 1b (D): the checks run behind the split's firewall ------------------------------
def test_a_check_capped_inside_the_holdout_refuses() -> None:
    _refused_reality = pytest.raises(hct.RealityRefused)
    with _refused_reality as exc:
        hct.check_r1(_ladder("80532.45"), max_close_date="2026-08-10")
    assert exc.value.code in ("ROW_AFTER_MAX_CLOSE_DATE", "MAX_CLOSE_DATE_IN_HOLDOUT")
    held = _ladder("80532.45", close="2026-08-10T16:00:00Z")
    with pytest.raises(hct.RealityRefused) as exc:
        hct.check_r1(held, max_close_date="2026-08-10")
    assert exc.value.code == "MAX_CLOSE_DATE_IN_HOLDOUT"


def test_a_forward_capped_check_refuses_a_holdout_dated_row() -> None:
    rows = _ladder("80532.45") + _ladder("80532.45", event="KXBTC-26AUG1012",
                                         close="2026-08-10T16:00:00Z")  # fmt: skip
    with pytest.raises(hct.RealityRefused) as exc:
        hct.check_r1(rows, max_close_date=MAXD)
    assert exc.value.code == "ROW_NOT_FORWARD"
    _refused(lambda: hp.build_crypto_terms("w", rows, train_end=MAXD), "ROW_NOT_FORWARD")


def test_a_train_capped_check_reads_train_rows_only() -> None:
    train = _ladder("80532.45", event="KXBTC-26JUN2112", close="2026-06-21T16:00:00Z")
    assert hct.check_r1(train, max_close_date="2026-06-21").passed  # control: TRAIN is read
    early = _ladder("80532.45", event="KXBTC-24OCT2412", close="2024-10-24T16:00:00Z")
    with pytest.raises(hct.RealityRefused) as exc:
        hct.check_r1(train + early, max_close_date="2026-06-21")
    assert exc.value.code == "ROW_NOT_TRAIN"


# ── fee terms: the venue's read at card build (tau 2026-10-29) ───────────────────────


def _card(fee: Any) -> dict[str, Any]:
    rows = _all_rows()
    terms = hp.build_crypto_terms("w", rows, train_end=TE)
    return hp.terms_card("crypto", "w", TE, AS_OF, terms, reality=_passing_reality(rows), fee=fee)


def _no_verified_note(card: dict[str, Any]) -> bool:
    return not any("VERIFIED (venue" in n for n in card["notes"])


def test_the_cards_multiplier_times_the_base_coefficient_is_kalshi_fee_cents() -> None:
    """The pin: every crypto series' multiplier x the base coefficient is exactly the 7/100
    ``kalshi_fee_cents`` charges, at every price and size (ceil once on the aggregate)."""
    import math
    from fractions import Fraction

    from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

    for name, (fee_type, mult) in hp.CRYPTO_FEE_TERMS.items():
        rate = Fraction(mult) * hp.CRYPTO_FEE_BASE_COEFFICIENT
        assert (fee_type, rate) == ("quadratic", Fraction(7, 100)), name
        for p in range(1, 100):
            for c in (1, 2, 7, 100, 1000):
                assert kalshi_fee_cents(p, c) == math.ceil(rate * c * p * (100 - p) / 100), (p, c)


def test_the_venues_read_as_answered_carries_the_cards_fee_terms() -> None:
    assert hp.crypto_fee_problems(FEE, AS_OF) == []


@pytest.mark.parametrize(
    ("ticker", "field", "value"),
    [("KXBTC", "fee_type", "quadratic_with_maker_fees"), ("KXETH", "fee_type", "flat"),
     ("KXBTC", "fee_multiplier", 0.5), ("KXETH", "fee_multiplier", 2),
     ("KXBTC", "fee_multiplier", "1"), ("KXBTC", "fee_multiplier", True),
     ("KXETH", "fee_multiplier", None)],
)  # fmt: skip
def test_a_venue_fee_change_refuses_the_card(ticker: str, field: str, value: Any) -> None:
    """TERMS_FEE_DRIFT: a venue change after the card's verification fails closed, and the
    VERIFIED note is not emitted."""
    fee = _fee()
    fee["series"][ticker][field] = value
    (problem,) = hp.crypto_fee_problems(fee, AS_OF)
    assert problem.startswith(f"[TERMS_FEE_DRIFT] {ticker}:")
    card = _card(fee)
    assert card["status"] == hp.TERMS_UNVERIFIED and problem in card["unverified_items"]
    assert _no_verified_note(card)


@pytest.mark.parametrize(
    ("scheduled", "drift"),
    [("2026-10-21T23:59:59Z", False), ("2026-10-22T00:00:00Z", True),
     ("2026-11-15T00:00:00Z", True), ("not a time", True), (None, True)],
)  # fmt: skip
def test_a_fee_change_the_card_has_not_seen_refuses(scheduled: Any, drift: bool) -> None:
    """Any series fee change scheduled on or after 2026-10-22 (the day after the series'
    last update), or one whose time cannot be read, is TERMS_FEE_DRIFT; both sides of the
    bound."""
    entry = {"id": "x", "series_ticker": "KXETH", "fee_type": "quadratic",
             "fee_multiplier": 1, "scheduled_ts": scheduled}  # fmt: skip
    fee = _fee()
    fee["fee_changes"]["KXETH"] = [entry]
    problems = hp.crypto_fee_problems(fee, AS_OF)
    assert bool(problems) is drift
    if drift:
        assert problems[0].startswith("[TERMS_FEE_DRIFT] KXETH: a venue fee change")


@pytest.mark.parametrize(
    ("retrieved_at", "stale"),
    [("2026-10-26T04:00:00Z", False), ("2026-10-26T03:59:59Z", True),
     ("2026-10-28T04:00:00Z", False), ("2026-10-28T04:00:01Z", True),
     ("2026-10-26T04:00:00+00:00", True), (None, True)],
)  # fmt: skip
def test_a_fee_read_more_than_a_day_from_the_card_is_stale(retrieved_at: Any, stale: bool) -> None:
    """TERMS_FEE_STALE: the read must be within 24 h of the card's as_of (both sides of both
    bounds); an unreadable stamp is stale, never current. The bounds are AS_OF +- 24 h:
    AS_OF is 2026-10-27T04:00Z here (#2748's as_of rule: the end of train_end's ET day),
    so #2746's 00:00Z bounds are shifted by the same 4 h."""
    fee = _fee(retrieved_at=retrieved_at)
    problems = hp.crypto_fee_problems(fee, AS_OF)
    assert any(p.startswith("[TERMS_FEE_STALE]") for p in problems) is stale
    if stale:
        assert _no_verified_note(_card(fee))


def test_a_fee_read_not_made_refuses_the_card() -> None:
    """TERMS_FEE_UNREAD: no read, a series object missing, or its fee-change history missing."""
    assert hp.crypto_fee_problems(None, AS_OF) == [
        "[TERMS_FEE_UNREAD] no venue fee read at card build"
    ]
    fee = _fee()
    del fee["series"]["KXETH"]
    assert hp.crypto_fee_problems(fee, AS_OF) == [
        "[TERMS_FEE_UNREAD] KXETH: no venue series object"
    ]
    fee = _fee()
    del fee["fee_changes"]["KXBTC"]
    assert hp.crypto_fee_problems(fee, AS_OF) == [
        "[TERMS_FEE_UNREAD] KXBTC: no venue fee-change history"
    ]
    card = _card(None)
    assert any(u.startswith("[TERMS_FEE_UNREAD]") for u in card["unverified_items"])
    assert _no_verified_note(card) and card["fee_read"] is None


def test_only_the_crypto_card_takes_a_fee_read() -> None:
    with pytest.raises(PacketRefused, match="BAD_FEE_SERIES"):
        hp.terms_card("weather", "w", TE, AS_OF, [], fee=FEE)
