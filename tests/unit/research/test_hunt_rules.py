"""sibyl.research.hunt_rules: the parametrised rule catalog a hunt spec names (PLAN §20 #1)."""

from __future__ import annotations

import copy
import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_rules

REPO = Path(__file__).resolve().parents[3]
T0 = datetime(2026, 10, 20, 18, 0, tzinfo=UTC)
CLOSE = T0 + timedelta(hours=30)  # the quote below is observed at T0 - 60s


def _row(
    ticker: str = "KXHIGHCHI-26OCT21-B75.5",
    *,
    bid: int | None = 49,
    ask: int | None = 50,
    observed: datetime = T0 - timedelta(seconds=60),
    close: Any = CLOSE.isoformat(),
    features: dict[str, Any] | None = None,
) -> hunt.DecisionRow:
    feats = {"close_ts": close} if features is None else features
    return hunt.DecisionRow(
        "d1", T0, "KXHIGHCHI-26OCT21", ticker, hunt.Snapshot(ticker, observed, bid, ask, 0, 0),
        feats,
    )  # fmt: skip


#: The refusal when a decision carries no time to close for its ticker.
NEITHER = "has neither features['ttc_h']['KXHIGHCHI-26OCT21-B75.5'] nor features['close_ts']"
G1_PARAMS = {
    "side": "YES", "ask_lo_c": 41, "ask_hi_c": 60, "ttc_lo_h": 24, "ttc_hi_h": 48,
    "require_two_sided": True,
}  # fmt: skip
G3_PARAMS = {"side": "NO", "ask_lo_c": 81, "ask_hi_c": 95, "require_two_sided": True}


def _spec(name: str = "band_ttc_side", params: Any = None, size: Any = 10) -> dict[str, Any]:
    p = copy.deepcopy(G1_PARAMS if params is None else params)
    trade: dict[str, Any] = {} if size is None else {"size": size}
    return {
        "signal": {"kind": "rule_ref", "rule_ref": f"{hunt_rules.MODULE}:{name}", "params": p},
        "trade_rule": trade,
    }


# ── the catalog as exported ────────────────────────────────────────────────────


def test_catalog_exports_names_schemas_and_docs() -> None:
    cat = hunt_rules.catalog()
    assert [e["name"] for e in cat] == ["band_ttc_side", "tail_geometry_side"]
    by = {e["name"]: e for e in cat}
    assert set(by["band_ttc_side"]["params"]) == set(G1_PARAMS)
    assert set(by["tail_geometry_side"]["params"]) == set(G3_PARAMS)
    for e in cat:
        assert e["rule_ref"] == f"sibyl.research.hunt_rules:{e['name']}"
        assert e["doc"].strip()
        for schema in e["params"].values():
            assert schema["type"] in {"enum", "int", "number", "bool"}
            assert schema["doc"].strip()
    json.dumps(cat)  # machine-readable: plain JSON


def test_catalog_is_a_copy_not_the_live_table() -> None:
    hunt_rules.catalog()[0]["params"].clear()
    assert hunt_rules.catalog()[0]["params"]


def test_module_constant_is_this_module() -> None:
    assert hunt_rules.MODULE == hunt_rules.__name__ == "sibyl.research.hunt_rules"


# ── rule_for: fail closed ──────────────────────────────────────────────────────


def _refused(spec: Any, needle: str) -> None:
    """Every binding refusal is a spec problem under hunt_spec's V7 code, RULE_REF."""
    with pytest.raises(hunt.SpecRefused) as exc:
        hunt_rules.rule_for(spec)
    assert exc.value.reason.startswith("RULE_REF:"), exc.value.reason
    assert needle in exc.value.reason, exc.value.reason


def test_unknown_name_is_refused() -> None:
    _refused(_spec("band_ttc_rule"), "not in the hunt_rules catalog")


def test_lookup_refuses_unknown_names() -> None:
    assert hunt_rules.lookup("band_ttc_side")["name"] == "band_ttc_side"
    with pytest.raises(
        hunt.SpecRefused, match="^RULE_REF:rule 'rule_for' is not in the hunt_rules catalog"
    ):
        hunt_rules.lookup("rule_for")
    with pytest.raises(hunt.SpecRefused, match="not in the hunt_rules catalog"):
        hunt_rules.lookup("")


@pytest.mark.parametrize(
    "ref",
    ["band_ttc_side", "sibyl.research.hunt:band_ttc_side", "rules/wx.py:band_ttc_side",
     "sibyl.research.hunt_rules.band_ttc_side", " sibyl.research.hunt_rules:band_ttc_side",
     None, 7],
)  # fmt: skip
def test_rule_ref_outside_the_module_is_refused(ref: Any) -> None:
    spec = _spec()
    spec["signal"]["rule_ref"] = ref
    _refused(spec, "is not sibyl.research.hunt_rules:<name>")


def test_shape_problems_are_refused() -> None:
    _refused([], "spec is not a mapping")
    _refused({"signal": "x"}, "signal is not a mapping")
    spec = _spec()
    del spec["signal"]["params"]
    _refused(spec, "signal.params is not a mapping")
    _refused(_spec(params=[1, 2]), "signal.params is not a mapping")


def test_missing_and_extra_params_are_refused() -> None:
    p = dict(G1_PARAMS)
    del p["ttc_hi_h"]
    _refused(_spec(params=p), "missing ['ttc_hi_h']")
    _refused(_spec(params={**G1_PARAMS, "max_ask": 5}), "unknown ['max_ask']")
    # tail_geometry_side has no ttc band: G1's params there are EXTRA, never ignored
    _refused(_spec("tail_geometry_side", G1_PARAMS), "unknown ['ttc_hi_h', 'ttc_lo_h']")


@pytest.mark.parametrize(
    ("key", "value", "needle"),
    [
        ("side", "yes", "side 'yes' is not one of"),
        ("side", "BOTH", "side 'BOTH' is not one of"),
        ("ask_lo_c", 41.0, "ask_lo_c 41.0 is not an int"),
        ("ask_lo_c", True, "ask_lo_c True is not an int"),
        ("ask_lo_c", "41", "ask_lo_c '41' is not an int"),
        ("ask_lo_c", 0, "ask_lo_c 0 is not in [1, 99]"),
        ("ask_hi_c", 100, "ask_hi_c 100 is not in [1, 99]"),
        ("ttc_lo_h", "24", "ttc_lo_h '24' is not a finite number"),
        ("ttc_lo_h", False, "ttc_lo_h False is not a finite number"),
        ("ttc_hi_h", float("inf"), "ttc_hi_h inf is not a finite number"),
        ("ttc_hi_h", float("nan"), "ttc_hi_h nan is not a finite number"),
        ("require_two_sided", 1, "require_two_sided 1 is not a bool"),
    ],
)
def test_ill_typed_params_are_refused(key: str, value: Any, needle: str) -> None:
    _refused(_spec(params={**G1_PARAMS, key: value}), needle)


def test_ask_edges_1_and_99_are_accepted() -> None:
    """The [1, 99] schema bound is inclusive at BOTH ends (0 and 100 are refused above)."""
    wide = {**G1_PARAMS, "ask_lo_c": 1, "ask_hi_c": 99, "require_two_sided": False}
    rule = hunt_rules.rule_for(_spec(params=wide))
    assert rule([_row(bid=98, ask=99), _row("KXHIGHCHI-26OCT21-B77.5", bid=0, ask=1)]) == [
        ("KXHIGHCHI-26OCT21-B75.5", "YES", 10),
        ("KXHIGHCHI-26OCT21-B77.5", "YES", 10),
    ]
    hunt_rules.rule_for(_spec(params={**G1_PARAMS, "ask_lo_c": 99, "ask_hi_c": 99}))
    hunt_rules.rule_for(_spec(params={**G1_PARAMS, "ask_lo_c": 1, "ask_hi_c": 1}))


def test_inverted_bands_are_refused_and_equal_edges_are_one_band() -> None:
    _refused(_spec(params={**G1_PARAMS, "ask_lo_c": 61}), "ask band [61, 60] is inverted")
    hunt_rules.rule_for(_spec(params={**G1_PARAMS, "ask_lo_c": 60}))  # [60, 60]: one price
    _refused(_spec(params={**G1_PARAMS, "ttc_lo_h": 48}), "ttc band [48, 48) is empty")
    _refused(_spec(params={**G1_PARAMS, "ttc_lo_h": 49}), "ttc band [49, 48) is empty")
    hunt_rules.rule_for(_spec(params={**G1_PARAMS, "ttc_lo_h": 47.999}))


@pytest.mark.parametrize("size", [0, -1, 1.0, True, "10"])
def test_bad_trade_size_is_refused(size: Any) -> None:
    _refused(_spec(size=size), "trade_rule.size")


def test_absent_trade_size_is_the_harness_default_one() -> None:
    rule = hunt_rules.rule_for(_spec(size=None))
    assert rule([_row()]) == [("KXHIGHCHI-26OCT21-B75.5", "YES", hunt.declared_size({}))]


def test_rule_for_does_not_alias_the_spec() -> None:
    spec = _spec()
    rule = hunt_rules.rule_for(spec)
    spec["signal"]["params"]["ask_hi_c"] = 45
    assert rule([_row(ask=50)]) != []


# ── band_ttc_side: the ask of the side bought, inclusive; ttc half-open ─────────


def test_g1_buys_yes_at_size_inside_both_bands() -> None:
    rule = hunt_rules.rule_for(_spec())
    assert rule([_row()]) == [("KXHIGHCHI-26OCT21-B75.5", "YES", 10)]


@pytest.mark.parametrize(
    ("ask", "bought"), [(40, False), (41, True), (60, True), (61, False)]
)  # fmt: skip
def test_yes_band_edges_from_both_sides(ask: int, bought: bool) -> None:
    rule = hunt_rules.rule_for(_spec())
    assert bool(rule([_row(bid=ask - 1, ask=ask)])) is bought


@pytest.mark.parametrize(
    ("yes_bid", "bought"), [(60, False), (59, True), (40, True), (39, False)]
)  # fmt: skip
def test_no_band_is_on_the_no_ask_from_both_sides(yes_bid: int, bought: bool) -> None:
    """NO is bought at 100 - yes_bid (Snapshot.ask): a NO band [41, 60] is yes_bid 40..59."""
    rule = hunt_rules.rule_for(_spec(params={**G1_PARAMS, "side": "NO"}))
    got = rule([_row(bid=yes_bid, ask=yes_bid + 1)])
    assert got == ([("KXHIGHCHI-26OCT21-B75.5", "NO", 10)] if bought else [])


def test_band_reads_the_side_bought_not_the_yes_ask() -> None:
    """yes_ask 50 is in [41, 60] but a NO bought at 100 - 30 = 70 is not."""
    rule = hunt_rules.rule_for(_spec(params={**G1_PARAMS, "side": "NO"}))
    assert rule([_row(bid=30, ask=50)]) == []


@pytest.mark.parametrize(
    ("hours", "bought"),
    [(23.999, False), (24, True), (47.999, True), (48, False)],
)
def test_ttc_edges_from_both_sides(hours: float, bought: bool) -> None:
    """ttc_h = close_ts - the visible quote's observed_at: [24, 48) as the generator wrote."""
    obs = T0 - timedelta(seconds=60)
    rule = hunt_rules.rule_for(_spec())
    assert bool(rule([_row(close=(obs + timedelta(hours=hours)).isoformat())])) is bought


def test_ttc_is_measured_at_the_quote_not_the_decision() -> None:
    obs = T0 - timedelta(seconds=100)
    close = (obs + timedelta(hours=48)).isoformat()  # decision_ts is 47.97h before close
    assert hunt_rules.rule_for(_spec())([_row(observed=obs, close=close)]) == []


def test_ttc_reads_a_datetime_close_too() -> None:
    assert hunt_rules.rule_for(_spec())([_row(close=CLOSE)]) != []


@pytest.mark.parametrize(
    ("features", "needle"),
    [
        ({}, NEITHER),
        ({"close_ts": None}, NEITHER),
        ({"close_ts": "2026-10-22T00:00:00"}, "has no zone"),
        ({"close_ts": "tomorrow"}, "is not an ISO timestamp"),
        ({"close_ts": 1761000000}, "is not an ISO timestamp"),
    ],
)
def test_missing_or_bad_close_refuses_the_run(features: dict[str, Any], needle: str) -> None:
    """A rule that cannot see the close is a rule bug, never a no-trade."""
    rule = hunt_rules.rule_for(_spec())
    with pytest.raises(hunt.SpecRefused) as exc:
        rule([_row(features=features)])
    assert needle in exc.value.reason
    assert not exc.value.reason.startswith("RULE_REF")  # a run refusal, not a spec problem


def test_close_is_not_read_when_the_price_is_out_of_band() -> None:
    assert hunt_rules.rule_for(_spec())([_row(ask=90, features={})]) == []


# ── ttc_h: the view's own hours win; close_ts is the fallback ──────────────────

TICKER = "KXHIGHCHI-26OCT21-B75.5"
#: A close_ts that puts the visible quote OUTSIDE [24, 48): only the ttc_h branch buys.
FAR = (T0 + timedelta(hours=100)).isoformat()


@pytest.mark.parametrize(
    ("hours", "bought"),
    [(23.999, False), (24, True), (24.0, True), (47.999, True), (48, False), (48.0, False)],
)  # fmt: skip
def test_ttc_h_edges_from_both_sides(hours: float, bought: bool) -> None:
    """features['ttc_h'][ticker] is banded [24, 48) exactly as stamped (lo in, hi out)."""
    rule = hunt_rules.rule_for(_spec())
    assert bool(rule([_row(features={"ttc_h": {TICKER: hours}})])) is bought


def test_ttc_h_wins_over_close_ts() -> None:
    rule = hunt_rules.rule_for(_spec())
    both_in_ttc = {"ttc_h": {TICKER: 30.0}, "close_ts": FAR}
    assert rule([_row(features=both_in_ttc)]) == [(TICKER, "YES", 10)]
    both_out_ttc = {"ttc_h": {TICKER: 100.0}, "close_ts": CLOSE.isoformat()}
    assert rule([_row(features=both_out_ttc)]) == []


@pytest.mark.parametrize(
    ("close", "bought"), [(CLOSE.isoformat(), True), (FAR, False)]
)  # fmt: skip
def test_ttc_h_for_another_ticker_only_falls_back_to_close_ts(close: str, bought: bool) -> None:
    """No cross-ticker leak: another ticker's ttc_h is never this row's."""
    rule = hunt_rules.rule_for(_spec())
    feats = {"ttc_h": {"KXHIGHCHI-26OCT21-B73.5": 30.0}, "close_ts": close}
    assert bool(rule([_row(features=feats)])) is bought


@pytest.mark.parametrize(
    "ttc_h", [{}, {"KXHIGHCHI-26OCT21-B73.5": 30.0}], ids=["empty", "other-ticker"]
)
def test_ttc_h_for_another_ticker_and_no_close_refuses(ttc_h: dict[str, float]) -> None:
    rule = hunt_rules.rule_for(_spec())
    with pytest.raises(hunt.SpecRefused) as exc:
        rule([_row(features={"ttc_h": ttc_h})])
    assert NEITHER in exc.value.reason
    assert not exc.value.reason.startswith("RULE_REF")


@pytest.mark.parametrize(
    ("ttc_h", "needle"),
    [({TICKER: float("nan")}, "nan is not a finite number of hours"),
     ({TICKER: float("inf")}, "inf is not a finite number of hours"),
     ({TICKER: float("-inf")}, "-inf is not a finite number of hours"),
     ({TICKER: "30"}, "'30' is not a finite number of hours"),
     ({TICKER: None}, "None is not a finite number of hours"),
     ({TICKER: True}, "True is not a finite number of hours"),
     (30.0, "features['ttc_h'] 30.0 is not a mapping of ticker -> hours"),
     ([30.0], "is not a mapping of ticker -> hours")],
)  # fmt: skip
def test_a_bad_ttc_h_refuses_and_never_falls_back(ttc_h: Any, needle: str) -> None:
    """A stamped but unreadable ttc_h is a view bug: the run refuses even with a close_ts."""
    rule = hunt_rules.rule_for(_spec())
    with pytest.raises(hunt.SpecRefused) as exc:
        rule([_row(features={"ttc_h": ttc_h, "close_ts": CLOSE.isoformat()})])
    assert needle in exc.value.reason
    assert not exc.value.reason.startswith("RULE_REF")


def test_ttc_h_accepts_an_int_hour() -> None:
    assert hunt_rules.rule_for(_spec())([_row(features={"ttc_h": {TICKER: 30}})]) != []


def test_ttc_h_is_not_read_when_the_price_is_out_of_band() -> None:
    bad = {"ttc_h": {TICKER: float("nan")}}
    assert hunt_rules.rule_for(_spec())([_row(ask=90, features=bad)]) == []


@pytest.mark.parametrize(
    ("bid", "ask", "two_sided"),
    [(None, 50, False), (0, 50, False), (49, 50, True), (50, 50, False), (51, 50, False),
     (1, 2, True), (49, 99, True), (49, 100, False), (49, None, False)],
)  # fmt: skip
def test_two_sided_is_bid_ge_1_ask_le_99_ask_gt_bid(
    bid: int | None, ask: int | None, two_sided: bool
) -> None:
    assert hunt_rules.two_sided(hunt.Snapshot("x", T0, bid, ask)) is two_sided


def test_require_two_sided_drops_a_one_sided_book_and_false_keeps_it() -> None:
    one_sided = _row(bid=0, ask=50)
    assert hunt_rules.rule_for(_spec())([one_sided]) == []
    loose = hunt_rules.rule_for(_spec(params={**G1_PARAMS, "require_two_sided": False}))
    assert loose([one_sided]) == [("KXHIGHCHI-26OCT21-B75.5", "YES", 10)]


def test_no_ask_is_no_trade() -> None:
    loose = hunt_rules.rule_for(_spec(params={**G1_PARAMS, "require_two_sided": False}))
    assert loose([_row(bid=49, ask=None)]) == []
    no = hunt_rules.rule_for(_spec(params={**G1_PARAMS, "side": "NO", "require_two_sided": False}))
    assert no([_row(bid=None, ask=50)]) == []


def test_g2_params_are_g2s_bands() -> None:
    g2 = {**G1_PARAMS, "ask_lo_c": 61, "ask_hi_c": 80, "ttc_lo_h": 12}
    rule = hunt_rules.rule_for(_spec(params=g2))
    obs = T0 - timedelta(seconds=60)
    at = (obs + timedelta(hours=12)).isoformat()
    assert rule([_row(bid=69, ask=70, close=at), _row(ask=50)]) == [
        ("KXHIGHCHI-26OCT21-B75.5", "YES", 10)
    ]


# ── tail_geometry_side: threshold (T) strikes only ─────────────────────────────


@pytest.mark.parametrize(
    ("ticker", "tail"),
    [("KXHIGHCHI-26OCT21-T74", True), ("KXHIGHCHI-26OCT21-T74.5", True),
     ("KXHIGHCHI-26OCT21-B75.5", False), ("KXHIGHCHI-26OCT21-TX", False),
     ("KXHIGHCHI-26OCT21-T", False), ("KXHIGHCHI-T74-B75.5", False), ("T74", False), ("KXHIGHCHI-T74", False),
     ("KXHIGHCHI-26OCT21-T74-1", False), ("KXHIGHCHI-26OCT21-t74", False),
     ("KXHIGHCHI-26OCT21-T7.", False), ("KXHIGHCHI-26OCT21-XT74", False)],
)  # fmt: skip
def test_threshold_strike_is_the_last_segment_t_number(ticker: str, tail: bool) -> None:
    assert hunt_rules.is_threshold_strike(ticker) is tail


@pytest.mark.parametrize(
    ("yes_bid", "bought"), [(20, False), (19, True), (5, True), (4, False)]
)  # fmt: skip
def test_g3_buys_no_on_tails_with_no_ask_band_edges(yes_bid: int, bought: bool) -> None:
    """G3: NO at 100 - yes_bid in [81, 95] (yes_bid 5..19), threshold tickers only."""
    rule = hunt_rules.rule_for(_spec("tail_geometry_side", G3_PARAMS))
    tail = _row("KXHIGHCHI-26OCT21-T74", bid=yes_bid, ask=yes_bid + 2, features={})
    got = rule([tail])
    assert got == ([("KXHIGHCHI-26OCT21-T74", "NO", 10)] if bought else [])


def test_g3_skips_brackets_and_one_sided_tails() -> None:
    rule = hunt_rules.rule_for(_spec("tail_geometry_side", G3_PARAMS))
    bracket = _row("KXHIGHCHI-26OCT21-B75.5", bid=10, ask=12)
    one_sided = _row("KXHIGHCHI-26OCT21-T80", bid=10, ask=100)
    tail = _row("KXHIGHCHI-26OCT21-T70", bid=10, ask=12)
    assert rule([bracket, one_sided, tail]) == [("KXHIGHCHI-26OCT21-T70", "NO", 10)]


def test_g3_yes_side_reads_the_yes_ask() -> None:
    rule = hunt_rules.rule_for(_spec("tail_geometry_side", {**G3_PARAMS, "side": "YES"}))
    assert rule([_row("KXHIGHCHI-26OCT21-T74", bid=85, ask=88)]) == [
        ("KXHIGHCHI-26OCT21-T74", "YES", 10)
    ]
    assert rule([_row("KXHIGHCHI-26OCT21-T74", bid=96, ask=97)]) == []


# ── the params are in the rule's identity (ADR-032 A17) ────────────────────────


def test_param_sets_are_fingerprinted() -> None:
    ident = hunt.rule_ast_digest
    g1a, g1b = hunt_rules.rule_for(_spec()), hunt_rules.rule_for(_spec())
    assert ident(g1a) == ident(g1b)
    g2 = hunt_rules.rule_for(_spec(params={**G1_PARAMS, "ask_lo_c": 61, "ask_hi_c": 80}))
    assert ident(g1a) != ident(g2)
    distinct = {ident(g1a), ident(g2)}
    for key, value in [("side", "NO"), ("ask_lo_c", 42), ("ask_hi_c", 59), ("ttc_lo_h", 12),
                       ("ttc_hi_h", 47), ("require_two_sided", False)]:  # fmt: skip
        distinct.add(ident(hunt_rules.rule_for(_spec(params={**G1_PARAMS, key: value}))))
    distinct.add(ident(hunt_rules.rule_for(_spec(size=1))))
    distinct.add(ident(hunt_rules.rule_for(_spec("tail_geometry_side", G3_PARAMS))))
    assert len(distinct) == 10
    # 48 and 48.0 are one band: the rule binds hours as float
    assert ident(hunt_rules.rule_for(_spec(params={**G1_PARAMS, "ttc_hi_h": 48.0}))) == ident(g1a)


def test_spec_fingerprints_differ_with_params() -> None:
    from unit.research.test_hunt import CARD
    from unit.research.test_hunt import _spec as harness_spec

    def fp(params: dict[str, Any]) -> str:
        s = harness_spec()
        s["signal"] = _spec(params=params)["signal"]
        return hunt.spec_fingerprint(s, CARD, hunt_rules.rule_for({**s, "trade_rule": {"size": 1}}))

    assert fp(G1_PARAMS) == fp(dict(G1_PARAMS))
    assert fp(G1_PARAMS) != fp({**G1_PARAMS, "ask_hi_c": 59})


# ── the real cycle-1 attempt-2 specs, re-expressed ─────────────────────────────


def test_attempt_2_survivors_bind() -> None:
    """G1/G2/G3's ``signal.logic`` as catalog params (the generator writes these)."""
    g1 = hunt_rules.rule_for(_spec())
    g2 = hunt_rules.rule_for(
        _spec(params={**G1_PARAMS, "ask_lo_c": 61, "ask_hi_c": 80, "ttc_lo_h": 12})
    )
    g3 = hunt_rules.rule_for(_spec("tail_geometry_side", G3_PARAMS))
    assert len({hunt.rule_ast_digest(r) for r in (g1, g2, g3)}) == 3


# ── the CONSUMER: the catalog rule over hunt_weather's REAL view ───────────────
#
# The fixture is a slice of the W43 TRAIN sandbox (every row of 13 events; see
# fixtures/hunt_weather_w43/extract.py for the command and the source sha). The rule's
# fills must be the kill query's population: the SAME bands over the sandbox's own ttc_h.

W43_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "hunt_weather_w43"
W43_SANDBOX = (
    REPO.parent / "sibyl" / ".claude" / "handoff" / "2026-10-22" / "pr3_cycle1b"
    / "packets_A" / "2026-W43" / "weather" / "train.sqlite"
)  # fmt: skip
W43_SHA256 = "b0f51acd8e70bfa8543f62942d61b5b952a25691f3d9b73118c3575e39600815"
G2_PARAMS = {**G1_PARAMS, "ask_lo_c": 61, "ask_hi_c": 80, "ttc_lo_h": 12}
WX_DDL = (
    "CREATE TABLE wx_quotes (prediction_id TEXT, ticker TEXT, event_ticker TEXT, series TEXT,"
    " target_date TEXT, predicted_at TEXT, quote_observed_at TEXT, yes_bid INTEGER,"
    " yes_ask INTEGER, quote_age_s INTEGER, ttc_h REAL, cluster_key TEXT) STRICT",
    "CREATE TABLE wx_verdicts (ticker TEXT, event_ticker TEXT, series TEXT, target_date TEXT,"
    " venue_result TEXT, venue_expiration_value REAL, venue_value_label TEXT, geometry TEXT,"
    " rules_primary TEXT)"
    " STRICT",
)  # fmt: skip
#: The kill query's population (the generator's SQL shape): (rows, distinct clusters; the
#: fixtures are keyed per event, the ``event`` partition).
KILL_SQL = """
SELECT count(*), count(DISTINCT cluster_key) FROM wx_quotes
WHERE yes_ask BETWEEN :lo AND :hi AND ttc_h >= :tlo AND ttc_h < :thi
  AND (NOT :two OR (yes_bid >= 1 AND yes_ask <= 99 AND yes_ask > yes_bid))
"""


def _wx_spec(params: dict[str, Any]) -> dict[str, Any]:
    """The canonical weather spec shape (#2663) naming the catalog rule."""
    return {
        "domain": "weather",
        "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
        "trade_rule": {"size": 1, "fill_mode": "size_unverified"},
        "signal": _spec(params=params)["signal"],
    }


def _fixture_sandbox(tmp_path: Path) -> Path:
    db = tmp_path / "train.sqlite"
    con = sqlite3.connect(db)
    for ddl in WX_DDL:
        con.execute(ddl)
    for table in ("quotes", "verdicts"):
        rows = json.loads((W43_FIXTURE / f"{table}.json").read_text())
        cols = sorted(rows[0])
        con.executemany(
            f"INSERT INTO wx_{table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [tuple(r[c] for c in cols) for r in rows],
        )
    con.execute("UPDATE wx_quotes SET cluster_key = event_ticker")  # the event partition
    con.commit()
    con.close()
    return db


def _event_keyed_copy(src: Path, tmp_path: Path) -> Path:
    """A copy of a pre-cluster-key sandbox keyed per event (``cluster_key = event_ticker``)."""
    db = tmp_path / "keyed.sqlite"
    shutil.copyfile(src, db)
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE wx_quotes ADD COLUMN cluster_key TEXT")
    con.execute("UPDATE wx_quotes SET cluster_key = event_ticker")
    con.commit()
    con.close()
    return db


def _fills_and_kill(db: Path, params: dict[str, Any]) -> tuple[tuple[int, int], tuple[int, int]]:
    from sibyl.research import hunt_weather

    spec = _wx_spec(params)
    book, _outcomes = hunt_weather.train_book(spec, db)
    fills = hunt._train_fills(spec, hunt_rules.rule_for(spec), book)
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        kill = con.execute(KILL_SQL, {
            "lo": params["ask_lo_c"], "hi": params["ask_hi_c"], "tlo": params["ttc_lo_h"],
            "thi": params["ttc_hi_h"], "two": params["require_two_sided"],
        }).fetchone()  # fmt: skip
    finally:
        con.close()
    return (len(fills), len({f.cluster for f in fills})), (kill[0], kill[1])


@pytest.mark.parametrize(
    ("params", "expected"),
    [(G1_PARAMS, (30, 11)), ({**G1_PARAMS, "require_two_sided": False}, (48, 13)),
     (G2_PARAMS, (21, 8))],
    ids=["G1-like", "G1-like-one-sided-ok", "G2-like"],
)  # fmt: skip
def test_the_catalog_rule_fills_the_kill_population_on_the_real_weather_view(
    tmp_path: Path, params: dict[str, Any], expected: tuple[int, int]
) -> None:
    """The rule reads the view's OWN ttc_h, so it and the kill query agree by construction.
    One decision per wx_quotes row here (no duplicate quote in W43), so fills == rows."""
    got, kill = _fills_and_kill(_fixture_sandbox(tmp_path), params)
    assert got == kill == expected


@pytest.mark.skipif(not W43_SANDBOX.exists(), reason="the W43 handoff sandbox is not here")
@pytest.mark.parametrize(
    ("params", "expected"),
    [(G1_PARAMS, (579, 176)), ({**G1_PARAMS, "require_two_sided": False}, (597, 178)),
     (G2_PARAMS, (218, 99))],
    ids=["G1-like", "G1-like-one-sided-ok", "G2-like"],
)  # fmt: skip
def test_the_catalog_rule_on_the_full_w43_sandbox(
    params: dict[str, Any], expected: tuple[int, int], tmp_path: Path
) -> None:
    """The full TRAIN sandbox, read-only and sha-checked. #2663's smoke (597 / 178, 218 / 99)
    did not require a two-sided book; 18 locked G1-band quotes (bid = ask) are the gap."""
    import hashlib

    assert hashlib.sha256(W43_SANDBOX.read_bytes()).hexdigest() == W43_SHA256
    got, kill = _fills_and_kill(_event_keyed_copy(W43_SANDBOX, tmp_path), params)
    assert got == kill == expected
