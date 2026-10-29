"""The crypto rule regime (tau rulings 2026-10-29, pre-registered before any TRAIN look):
``hunt_crypto.CRYPTO_RULE_REGIME_START`` (the date boundary) and the per-event rules-text
classification in ``hunt_crypto.build_view`` (``check_rules_text``).

Every row is SYNTHETIC (``test_hunt_crypto._ladder``: invented ladders and prices). The
current plain wording is the venue's own (the text ``test_hunt_crypto_terms`` pins R3 on);
the old-regime wordings are that text with the CFTC filings' clauses added, as tau's ruling
asks. No stored file, no probe fixture and no venue data is read.
"""

from __future__ import annotations

import ast
import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from sibyl.research import hunt_crypto
from sibyl.research import hunt_crypto_terms as hct
from sibyl.research.hunt import SpecRefused
from unit.research.test_hunt_crypto import (
    CANDLES,
    EV0,
    EV1,
    MARKETS,
    POP,
    _ladder,
    _minutes,
    _spec,
    _view,
    plain_market,
    plain_rp,
)

REPO = Path(__file__).resolve().parents[3]
START = hunt_crypto.CRYPTO_RULE_REGIME_START
PRE = "dropped_event:rule_regime_pre_2025_05_09"
OLD = "dropped_event:rule_text_old_regime"

# the filings' clauses, added to the current plain wording (tau's ruling: real-shaped old text)
TRIM = "the sixty seconds, excluding the highest and lowest 20% of values,"
TRIM_AMEND2 = "the sixty seconds excluding the top and bottom 20% of values"
FIVE_MIN = "the five minutes (300 seconds)"


def _with_window(markets: list[dict[str, Any]], event: str, window: str,
                 only: str | None = None) -> list[dict[str, Any]]:  # fmt: skip
    """``markets`` with ``event``'s rungs (``only``: that one suffix) re-texted: its own
    plain rules_primary with ``window`` in place of "the sixty seconds"."""
    out = []
    for m in markets:
        sfx = m["ticker"].rsplit("-", 1)[1]
        if m["event_ticker"] == event and (only is None or sfx == only):
            obj = json.loads(m["raw_json"])
            obj["rules_primary"] = plain_rp(m["series"], m["strike_type"], m["floor_strike"],
                                            m["cap_strike"], window=window)  # fmt: skip
            m = dict(m, raw_json=json.dumps(obj, sort_keys=True))
        out.append(m)
    return out


def _retext(markets: list[dict[str, Any]], ticker: str, **over: Any) -> list[dict[str, Any]]:
    out = []
    for m in markets:
        if m["ticker"] == ticker:
            obj = json.loads(m["raw_json"])
            obj.update(over)
            m = dict(m, raw_json=json.dumps(obj, sort_keys=True))
        out.append(m)
    return out


def _build(markets: list[dict[str, Any]], candles: list[dict[str, Any]] | None = None, *,
           check: bool = True) -> hunt_crypto.CryptoView:  # fmt: skip
    return hunt_crypto.build_view(_spec(), markets, CANDLES if candles is None else candles,
                                  None, k_bands=1, cadence_s=300, require_settlement_ts=False,
                                  check_rules_text=check)  # fmt: skip


# ── (1) the date boundary ───────────────────────────────────────────────────────


def test_the_regime_start_is_midnight_et_on_2025_05_09() -> None:
    assert START == datetime(2025, 5, 9, 4, 0, tzinfo=UTC)  # EDT: UTC-4
    assert START.tzinfo == ZoneInfo("America/New_York")
    assert START.utcoffset() == timedelta(hours=-4)
    assert (START.year, START.month, START.day, START.hour, START.minute) == (2025, 5, 9, 0, 0)
    assert hunt_crypto.RULE_REGIME_PRE == "rule_regime_pre_2025_05_09"


#: a prior closing 03:00Z (23:00 EDT 2025-05-08: PRE-regime), the event at the boundary
#: (03:00Z..04:00Z = 00:00 EDT 2025-05-09, KEPT), and one closing a second earlier (DROPPED)
B_OPEN = datetime(2025, 5, 9, 3, 0, tzinfo=UTC)
BP, BK, BD = "KXBTC-25MAY0823", "KXBTC-25MAY0900", "KXBTC-25MAY08D"


def _boundary(*, check: bool = True, keep_close: datetime = START,
              drop_close: datetime = START - timedelta(seconds=1)) -> hunt_crypto.CryptoView:  # fmt: skip
    # the fixture writes "...Z" strings: hand it UTC instants (START itself is in ET)
    keep_close, drop_close = keep_close.astimezone(UTC), drop_close.astimezone(UTC)
    prior = _ladder(BP, B_OPEN - timedelta(hours=1), yes="B80450", expval="80435.70",
                    settle=B_OPEN + timedelta(seconds=300))  # fmt: skip
    kept = _ladder(BK, keep_close - timedelta(hours=1), close_ts=keep_close)
    dropped = _ladder(BD, drop_close - timedelta(hours=1), close_ts=drop_close)
    candles = _minutes(BK, keep_close - timedelta(hours=1), POP)
    return _build(prior + kept + dropped, candles, check=check)


def test_a_close_one_second_before_the_start_drops_and_one_at_it_is_kept() -> None:
    view = _boundary()
    # the dropped event (03:59:59Z) and the prior (03:00Z) are both pre-regime: 2 events
    assert view.census[PRE] == 2, view.census
    assert view.census["events"] == 1
    assert {d.decision_id.split("@")[0] for d in view.book.decisions} == {BK}


def test_the_boundary_is_a_strict_less_than_at_the_exact_instant() -> None:
    """Both sides of the bound (the venue's close_time strings are whole seconds): an
    event closing AT the start is kept even when it is not the anchored one, so only the
    pre-regime prior is counted."""
    later = _boundary(keep_close=START + timedelta(hours=1), drop_close=START)
    assert later.census[PRE] == 1, later.census  # the prior (03:00Z) only
    # the event closing AT the start is in the view (anchored on the pre-regime prior);
    # the next one is anchored on it (no YES rung there: dropped later, not by the regime)
    assert later.census["events"] == 1
    assert later.census["dropped_event:anchor_yes_not_one"] == 1


def test_a_pre_regime_prior_still_anchors_the_first_regime_event() -> None:
    """A prior used only as an anchor is not regime-filtered (only its settled YES rung's
    value is read): BK's prior closes before the start and BK is still built on it."""
    view = _boundary()
    assert "dropped_event:no_prior" not in view.census
    assert view.census["events"] == 1


def test_the_boundary_runs_with_the_text_check_off() -> None:
    view = _boundary(check=False)
    assert view.census[PRE] == 2 and view.census["events"] == 1


def test_a_pre_regime_event_with_unrecognised_text_is_counted_not_refused() -> None:
    """The date check runs FIRST: an event before the start is dropped before its text is
    read, so its old wording (whatever it is) never refuses the build."""
    prior = _ladder(BP, B_OPEN - timedelta(hours=1), yes="B80450", expval="80435.70",
                    texts={"*": {"rules_primary": "Some other contract entirely."}})  # fmt: skip
    view = _build(prior)
    assert view.census[PRE] == 1


def test_the_regime_drop_precedes_the_selection_stamp() -> None:
    legacy = [dict(m, selection_version=1) for m in _ladder(BD, B_OPEN - timedelta(hours=1))]
    view = _build(legacy)
    assert view.census[PRE] == 1
    assert "dropped_event:selection_not_outcome_blind" not in view.census


# ── (2) the per-market classification ───────────────────────────────────────────


_RUNGS = {"between": ("80100", "80199.99"), "less": (None, "80100"),
          "greater": ("80699.99", None)}  # fmt: skip


@pytest.mark.parametrize(("series", "st", "custom"),
                         list(itertools.product(hct.SERIES, sorted(hct.STRIKE_TYPES),
                                                (True, False))))  # fmt: skip
def test_every_pinned_plain_text_is_plain_and_matches_no_old_marker(series: str, st: str,
                                                                    custom: bool) -> None:  # fmt: skip
    floor, cap = _RUNGS[st]
    m = plain_market(f"{series}-26OCT2512-X", series, st, floor, cap, custom=custom)
    assert hct.template_sha256(m) in hct.RULES_TEMPLATE_SHA256[(series, st)]
    assert hunt_crypto.old_regime_markers(m) == ()
    assert hunt_crypto.rules_text_class(m, series, st) == hunt_crypto.RULES_PLAIN


def test_the_markers_are_the_filings_phrases() -> None:
    assert hunt_crypto.OLD_REGIME_MARKERS == (
        "excluding the highest and lowest 20%",
        "excluding the top and bottom 20%",
        "five minutes (300 seconds)",
        "300 seconds",
    )


@pytest.mark.parametrize("marker", hunt_crypto.OLD_REGIME_MARKERS)
def test_each_marker_alone_makes_an_unpinned_text_old(marker: str) -> None:
    m = plain_market("KXBTC-26OCT2512-B80150", "KXBTC", "between", "80100", "80199.99",
                     rules_primary=plain_rp("KXBTC", "between", "80100", "80199.99",
                                            window=f"the sixty seconds ({marker})"))  # fmt: skip
    assert marker in hunt_crypto.old_regime_markers(m)
    assert hunt_crypto.rules_text_class(m, "KXBTC", "between") == hunt_crypto.RULES_OLD


@pytest.mark.parametrize(
    "window",
    [
        TRIM,
        TRIM_AMEND2,
        FIVE_MIN,
        "the  Five   MINUTES (300\nSeconds)",
        "the sixty seconds EXCLUDING THE HIGHEST AND\tLOWEST 20%",
    ],
)
def test_the_old_wordings_are_old_case_and_whitespace_folded(window: str) -> None:
    m = plain_market("KXETH-26OCT2512-T80100", "KXETH", "less", None, "80100",
                     rules_primary=plain_rp("KXETH", "less", None, "80100", window=window))  # fmt: skip
    assert hunt_crypto.rules_text_class(m, "KXETH", "less") == hunt_crypto.RULES_OLD


def _secondary(text: str) -> dict[str, Any]:
    return plain_market("KXBTC-26OCT2512-B80150", "KXBTC", "between", "80100", "80199.99",
                        rules_secondary=text)  # fmt: skip


@pytest.mark.parametrize("text", [
    "The average of the 1300 seconds of RTI prices.",
    "The average of the 300 secondsx of RTI prices.",
    "The average of the 300 seconds_ of RTI prices.",
    "The average of the 300 seconds5 of RTI prices.",
    "The average of the x300 seconds of RTI prices.",
])  # fmt: skip
def test_a_marker_inside_a_longer_token_does_not_match(text: str) -> None:
    """Word-anchored (tau ruling 2026-10-29, fold 2): a marker is not matched inside a
    longer token on either side."""
    assert hunt_crypto.old_regime_markers(_secondary(text)) == ()
    assert hunt_crypto.rules_text_class(_secondary(text), "KXBTC", "between") == (
        hunt_crypto.RULES_UNRECOGNISED
    )


@pytest.mark.parametrize("text", [
    "The average of the five minutes (300 seconds) of RTI prices.",
    "The average of the sixty seconds, rather than 300 seconds.",
    "300 seconds",
])  # fmt: skip
def test_a_marker_bounded_by_punctuation_or_the_text_edge_matches(text: str) -> None:
    assert "300 seconds" in hunt_crypto.old_regime_markers(_secondary(text))


def test_a_trim_marker_is_anchored_before_its_first_word() -> None:
    hit = _secondary("Excluding the highest and lowest 20% of values.")
    assert hunt_crypto.old_regime_markers(hit) == ("excluding the highest and lowest 20%",)
    glued = _secondary("Notexcluding the highest and lowest 20% of values.")
    assert hunt_crypto.old_regime_markers(glued) == ()


def test_a_marker_in_rules_secondary_counts() -> None:
    m = plain_market("KXBTC-26OCT2512-B80150", "KXBTC", "between", "80100", "80199.99",
                     rules_secondary="The average of the 300 seconds of RTI prices.")  # fmt: skip
    assert hunt_crypto.rules_text_class(m, "KXBTC", "between") == hunt_crypto.RULES_OLD


@pytest.mark.parametrize("over", [
    {"rules_primary": plain_rp("KXBTC", "between", "80100", "80199.99",
                               window="the thirty seconds")},
    {"settlement_timer_seconds": 30},
    {"rules_primary": ""},
    {"rules_primary": None, "rules_secondary": None},
])  # fmt: skip
def test_an_unpinned_text_without_a_marker_is_unrecognised(over: dict[str, Any]) -> None:
    m = plain_market("KXBTC-26OCT2512-B80150", "KXBTC", "between", "80100", "80199.99", **over)
    assert hunt_crypto.rules_text_class(m, "KXBTC", "between") == hunt_crypto.RULES_UNRECOGNISED


def test_plain_is_per_series_and_strike_type() -> None:
    """The KXBTC text under a KXETH key is not plain (and carries no marker)."""
    m = plain_market("KXBTC-26OCT2512-B80150", "KXBTC", "between", "80100", "80199.99")
    assert hunt_crypto.rules_text_class(m, "KXETH", "between") == hunt_crypto.RULES_UNRECOGNISED
    assert hunt_crypto.rules_text_class(m, "KXBTC", "less") == hunt_crypto.RULES_UNRECOGNISED


# ── (2) the event outcome in build_view ─────────────────────────────────────────


def test_an_all_plain_event_is_kept() -> None:
    view = _view()
    assert view.census["events"] == 1 and OLD not in view.census and PRE not in view.census


@pytest.mark.parametrize("window", [TRIM, TRIM_AMEND2, FIVE_MIN])
def test_an_old_text_event_after_the_start_drops_once_per_event(window: str) -> None:
    """A real-shaped old-text event dated AFTER 2025-05-09 (2026-10-25): the current plain
    wording with the filing's clause added, on every rung. Counted once for the event."""
    view = _build(_with_window(MARKETS, EV1, window))
    assert view.census[OLD] == 1, view.census
    assert view.census["events"] == 0 and not view.book.decisions


def test_an_old_text_event_dated_just_after_the_start_drops() -> None:
    prior = _ladder(BP, B_OPEN - timedelta(hours=1), yes="B80450", expval="80435.70")
    old = _with_window(_ladder(BK, B_OPEN), BK, TRIM)
    view = _build(prior + old, _minutes(BK, B_OPEN, POP))
    assert view.census[OLD] == 1 and view.census["events"] == 0


def test_a_mixed_plain_and_old_event_drops() -> None:
    view = _build(_with_window(MARKETS, EV1, FIVE_MIN, only="B80450"))
    assert view.census[OLD] == 1 and view.census["events"] == 0


def test_a_plain_and_unrecognised_event_refuses_naming_the_ticker_and_sha() -> None:
    bad = _with_window(MARKETS, EV1, "the thirty seconds", only="B80450")
    m = json.loads(next(r for r in bad if r["ticker"] == f"{EV1}-B80450")["raw_json"])
    sha = hct.template_sha256(m)
    with pytest.raises(SpecRefused) as exc:
        _build(bad)
    assert f"{EV1}-B80450" in exc.value.reason and sha[:12] in exc.value.reason
    assert "RULE_TEXT_UNRECOGNISED" in exc.value.reason


def test_an_old_and_unrecognised_event_refuses() -> None:
    bad = _with_window(_with_window(MARKETS, EV1, TRIM), EV1, "the thirty seconds",
                       only="B80550")  # fmt: skip
    with pytest.raises(SpecRefused, match=f"{EV1}-B80550"):
        _build(bad)


def test_a_row_without_rules_text_refuses() -> None:
    bare = [{k: v for k, v in m.items() if k != "raw_json"} if m["ticker"] == f"{EV1}-B80350"
             else m for m in MARKETS]  # fmt: skip
    with pytest.raises(SpecRefused, match=f"RULE_TEXT_UNRECOGNISED: {EV1}-B80350"):
        _build(bare)


@pytest.mark.parametrize("raw", ["{not json", "null", "[1, 2]"])
def test_a_raw_json_that_is_not_a_market_object_refuses(raw: str) -> None:
    bad = [dict(m, raw_json=raw) if m["ticker"] == f"{EV1}-B80350" else m for m in MARKETS]
    with pytest.raises(SpecRefused, match=f"{EV1}-B80350"):
        _build(bad)


def test_each_market_is_bound_by_its_own_text() -> None:
    """The rungs' texts differ by strike (each its own); one rung re-texted with ANOTHER
    rung's plain wording of another strike type is unrecognised (pinned per strike type)."""
    other = plain_rp("KXBTC", "greater", "80699.99", None)
    with pytest.raises(SpecRefused, match=f"{EV1}-B80350"):
        _build(_retext(MARKETS, f"{EV1}-B80350", rules_primary=other))


def test_the_text_check_off_skips_the_classification() -> None:
    bad = _with_window(MARKETS, EV1, "the thirty seconds", only="B80450")
    assert _build(bad, check=False).census["events"] == 1
    assert _build(_with_window(MARKETS, EV1, TRIM), check=False).census["events"] == 1


def test_a_prior_only_anchor_with_old_text_still_anchors() -> None:
    """EV0 (the prior) carries old text: it is counted dropped as an event, and EV1 is
    still anchored on its settled YES rung (an anchor's text is not read)."""
    view = _build(_with_window(MARKETS, EV0, TRIM))
    assert view.census[OLD] == 1 and view.census["events"] == 1


def test_the_text_drop_precedes_the_selection_stamp() -> None:
    old = [dict(m, selection_version=1) if m["event_ticker"] == EV1 else m
           for m in _with_window(MARKETS, EV1, TRIM)]  # fmt: skip
    view = _build(old)
    assert view.census[OLD] == 1
    assert "dropped_event:selection_not_outcome_blind" not in view.census


def test_check_rules_text_has_no_default() -> None:
    with pytest.raises(TypeError, match="check_rules_text"):
        hunt_crypto.build_view(
            _spec(), MARKETS, CANDLES, None, k_bands=1, require_settlement_ts=False
        )  # type: ignore[call-arg]


def test_an_all_plain_view_is_the_view_with_the_check_off() -> None:
    """The plain raw_json the fixtures now carry moves nothing else: the same decisions,
    snapshots and census as with the text check off."""
    a, b = _build(MARKETS), _build(MARKETS, check=False)
    assert [d.decision_id for d in a.book.decisions] == [d.decision_id for d in b.book.decisions]
    assert a.book.decisions and a.census == b.census and a.book.snapshots == b.book.snapshots


# ── every caller of hunt_crypto.build_view passes the value of its class ────────


def _crypto_build_view_calls() -> dict[tuple[str, str], Any]:
    """``(file, enclosing function) -> check_rules_text`` for every call of
    ``hunt_crypto.build_view`` under ``src/`` and ``scripts/`` (a bare ``build_view(`` only
    inside ``hunt_crypto.py`` itself)."""
    out: dict[tuple[str, str], Any] = {}
    for base in ("src", "scripts"):
        for path in sorted((REPO / base).rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(fn):
                    if not isinstance(node, ast.Call):
                        continue
                    f = node.func
                    crypto = (
                        isinstance(f, ast.Attribute)
                        and f.attr == "build_view"
                        and isinstance(f.value, ast.Name)
                        and f.value.id == "hunt_crypto"
                    )
                    bare = (isinstance(f, ast.Name) and f.id == "build_view"
                            and rel == "src/sibyl/research/hunt_crypto.py")  # fmt: skip
                    if not (crypto or bare):
                        continue
                    kw = {k.arg: k.value for k in node.keywords}
                    val = kw.get("check_rules_text")
                    out[(rel, fn.name)] = (val.value if isinstance(val, ast.Constant)
                                           else ast.dump(val) if val else "MISSING")  # fmt: skip
    return out


def test_every_production_caller_is_classified() -> None:
    """The holdout reader checks the text (True); the forward look cannot (its rows carry
    no rules text: #2755) and passes False. A NEW caller fails here until classified. No
    TRAIN production caller exists in ``src/`` or ``scripts/`` today (TRAIN views are built
    by the tests' TRAIN helpers, which pass True)."""
    assert _crypto_build_view_calls() == {
        ("src/sibyl/research/hunt_crypto.py", "load_holdout"): True,
        ("scripts/hunt/look_reader.py", "look_view"): False,
    }
