"""A forward registration needs no window, and a forward-only season has no clock (tau
2026-10-23, PR B1: the flywheel's forward leg).

* A forward charge never needed a RECORDED window (``_next_slot``'s forward branch never
  reads one; ``_card_matches_record`` admits an unrecorded id), but ``freeze_problems``
  demanded the card name ``window_id`` + ``holdout`` for both kinds. It is kind-aware now:
  a forward card may name no window (its fingerprint never included one, ADR-032 B11); a
  forward card that DOES name one is checked as before.
* ``--open-season`` with no clock records a FORWARD-ONLY season (``clock_end`` null,
  ``forward_only`` true): open with no end, never a validate's season (no window opens in
  it, no validate charges in it). A forward charge in it records a null ``clock_end`` and
  ``bar.span.end``, and every span check reads that span as unbounded. A season row with no
  clock that does not declare ``forward_only`` is still not an open season.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pytest

from sibyl.research import hunt
from sibyl.research.hunt import SpecRefused
from unit.research.test_hunt import (
    CARD,
    FWD_CARD,
    REG,
    RULE_REF,
    T0,
    TODAY,
    _book,
    _buy_yes,
    _Db,
    _dom,
    _freeze,
    _oracle,
    _set_clock,
    _spec,
    _tr,
    _window_row,
    no_sd_guard,
)


@pytest.fixture(autouse=True)
def _clock_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """test_hunt's module fixtures: TODAY's clock, and no sd-ratio guard on synthetic books."""
    _set_clock(monkeypatch, REG)
    no_sd_guard(monkeypatch)


@pytest.fixture()
def calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    """test_hunt's: calibration stubbed to pass (this file is about the ledger)."""
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


NO_WINDOW = {k: v for k, v in FWD_CARD.items() if k not in ("window_id", "holdout")}


def _open_ended(db: _Db, season: str = "wx-fwd") -> None:
    """A forward-only season row, as ``hunt.open_season(clock_end=None)`` writes it."""
    db.add(stage="season_open", outcome="ABANDONED", reason_code="season_open",
           idempotency_key=f"hunt-season:{_dom()}:{season}",
           reason_detail=json.dumps({"season": season, "clock_end": None,
                                     "forward_only": True}))  # fmt: skip


def _fwd_db() -> _Db:
    db = _Db(season=None, window=None)
    _open_ended(db)
    return db


def _card(**over: Any) -> dict[str, Any]:
    return {**NO_WINDOW, "season_id": "wx-fwd", **over}


# ── (3) a forward card needs no window ─────────────────────────────────────────


def test_freeze_problems_asks_a_window_of_a_validate_card_only() -> None:
    def window_problems(kind: str | None) -> list[str]:
        extra = {} if kind is None else {"kind": kind}
        out = hunt.freeze_problems(_spec(), NO_WINDOW, _buy_yes, RULE_REF, **extra)
        return [p for p in out if "window_id" in p]

    assert window_problems("forward") == []
    assert window_problems("validate") == ["the card names no window_id or holdout {start, end}"]
    assert window_problems(None) == window_problems("validate")  # the default is a validate


@pytest.mark.parametrize("kind", ["forward", "validate"])
def test_a_card_holdout_that_is_named_is_still_checked_for_either_kind(kind: str) -> None:
    bad = {**FWD_CARD, "holdout": {"start": "2026-08-31", "end": "2026-08-01"}}
    assert any("holdout" in p for p in hunt.freeze_problems(
        _spec(), bad, _buy_yes, RULE_REF, kind=kind))  # fmt: skip
    half = {**NO_WINDOW, "window_id": "wx-2026-08"}  # a window with no holdout
    assert any("window_id" in p for p in hunt.freeze_problems(
        _spec(), half, _buy_yes, RULE_REF, kind=kind))  # fmt: skip


def test_a_forward_freeze_charges_a_card_naming_no_window(calibrated) -> None:
    db = _Db(window=None)
    r = _freeze(db, kind="forward", card=NO_WINDOW)
    (charge,) = db.hunt
    assert (r.kind, r.slot, charge["stage"]) == ("forward", 1, "forward_charge")
    assert charge["idempotency_key"] == f"hunt-fwd:{_dom()}:wx-2026:1"
    # the same identity as through any window (ADR-032 B11)
    assert r.fingerprint == hunt.spec_fingerprint(_spec(), FWD_CARD, _buy_yes, "forward")


def test_a_validate_freeze_still_refuses_a_card_naming_no_window(calibrated) -> None:
    db = _Db()
    with pytest.raises(SpecRefused, match="no window_id"):
        _freeze(db, card={**NO_WINDOW, "season_id": "wx-2026"})
    assert db.hunt == []


def test_a_windowless_forward_span_still_may_not_read_a_recorded_holdout(calibrated) -> None:
    db = _Db(window=None)
    _window_row(db, "wx-2026-11", "2026-11-01", "2026-11-10")  # inside (today, the clock]
    with pytest.raises(SpecRefused, match="overlaps a declared holdout"):
        _freeze(db, kind="forward", card=NO_WINDOW)
    assert db.hunt == []


def test_a_windowless_forward_look_reads_after_registration(calibrated, monkeypatch) -> None:
    db = _Db(window=None)
    early, truth_e = _book(50, seed=3)
    late, truth_l = _book(50, seed=4, start_h=100)
    truth = {**truth_e, **truth_l}
    rule = _oracle(truth)
    _set_clock(monkeypatch, T0 + timedelta(hours=60))
    r = _freeze(db, kind="forward", card=NO_WINDOW, rule=rule, today=date(2026, 10, 18))
    both = hunt.Book.build(
        early.decisions + late.decisions,
        [s for b in (early, late) for v in b.snapshots.values() for s in v],
    )
    v = hunt.forward_look(_spec(), NO_WINDOW, rule, r, book=both, read_outcomes=lambda: truth,
                          db=db)  # fmt: skip
    assert v.passed and v.n_clusters == 50


# ── (4) a forward-only season: no clock ─────────────────────────────────────────


def test_open_season_with_no_clock_records_a_forward_only_season() -> None:
    db = _Db(season=None, window=None)
    s = hunt.open_season(db, domain=_dom(), season="wx-fwd", clock_end=None,
                         opened_by="dro", today=TODAY)  # fmt: skip
    assert s == hunt.Season("wx-fwd", None)
    (row,) = db.rows
    assert json.loads(row["reason_detail"]) == {
        "season": "wx-fwd", "clock_end": None, "forward_only": True, "opened": "2026-10-19",
    }  # fmt: skip
    assert hunt.open_season_of(db.rows, TODAY) == s
    assert hunt.open_season_of(db.rows, date(2099, 12, 31)) == s  # it never ends
    with pytest.raises(SpecRefused, match="one at a time"):
        hunt.open_season(db, domain=_dom(), season="wx-next", clock_end="2099-12-31",
                         opened_by="dro", today=TODAY)  # fmt: skip


def test_a_dated_season_is_unchanged() -> None:
    db = _Db(season=None, window=None)
    s = hunt.open_season(db, domain=_dom(), season="wx-27", clock_end="2027-03-31",
                         opened_by="dro", today=TODAY)  # fmt: skip
    assert s == hunt.Season("wx-27", "2027-03-31")
    assert "forward_only" not in json.loads(db.rows[0]["reason_detail"])
    assert hunt.open_season_of(db.rows, date(2027, 4, 1)) is None


@pytest.mark.parametrize(
    "detail",
    [{"season": "s"}, {"season": "s", "clock_end": None},
     {"season": "s", "clock_end": None, "forward_only": "yes"},
     {"season": "s", "forward_only": True}],
    ids=["no-clock", "null-clock", "flag-not-true", "flag-no-null-clock"],
)  # fmt: skip
def test_a_clockless_season_row_that_does_not_declare_forward_only_is_not_open(detail) -> None:
    rows = [{"stage": "season_open", "reason_detail": json.dumps(detail)}]
    assert hunt.open_season_of(rows, TODAY) is None


def test_no_window_opens_in_a_forward_only_season() -> None:
    db = _fwd_db()
    with pytest.raises(SpecRefused, match="forward-only"):
        hunt.open_window(db, domain=_dom(), window="wx-2026-11", start="2026-11-01",
                         end="2026-11-10", season="wx-fwd", units=55, opened_by="dro",
                         today=TODAY)  # fmt: skip
    assert len(db.rows) == 1


def test_no_validate_charges_in_a_forward_only_season(calibrated) -> None:
    db = _fwd_db()
    _window_row(db, "wx-2026-10", "2026-10-10", "2026-10-20", season="wx-fwd")
    with pytest.raises(SpecRefused, match="forward-only"):
        _freeze(db, card={**CARD, "season_id": "wx-fwd"})
    assert db.hunt == []


def test_a_forward_charge_in_a_forward_only_season_has_an_open_span(calibrated) -> None:
    db = _fwd_db()
    r = _freeze(db, kind="forward", card=_card())
    (charge,) = db.hunt
    detail, bar = json.loads(charge["reason_detail"]), json.loads(charge["bar"])
    assert detail["clock_end"] is None and detail["season"] == "wx-fwd"
    assert bar["span"]["start"] == "2026-10-19" and bar["span"]["end"] is None
    assert charge["idempotency_key"] == f"hunt-fwd:{_dom()}:wx-fwd:1" and r.slot == 1


def test_an_open_span_reads_an_n_reached_any_day(calibrated) -> None:
    db = _fwd_db()
    far = [{"n_clusters": 50, "decidable": True, "date_reached": "2099-12-31"}]
    assert _freeze(db, kind="forward", card=_card(), spec=_spec(detectable_effect=far)).slot == 1


def test_an_open_span_is_unbounded_in_every_overlap_check(calibrated) -> None:
    db = _fwd_db()
    _freeze(db, kind="forward", card=_card())
    rows = [dict(zip(hunt._LEDGER_COLUMNS, (r.get(c) for c in hunt._LEDGER_COLUMNS),
                     strict=True)) for r in db.rows]  # fmt: skip
    ((start, end),) = hunt._spans(rows, hunt.STAGE_FWD_CHARGE, "span")
    assert start == "2026-10-19" and end >= "9999-12-31"
    # a range that never ends overlaps any later holdout: the forward freeze's own check
    # refuses a holdout however late (a dated season's window, read beside the open span)
    db.add(stage="window_open", outcome="ABANDONED", reason_code="window_open",
           idempotency_key="late", reason_detail=json.dumps({
               "window": "late", "holdout": {"start": "2099-01-01", "end": "2099-01-02"},
               "season": "wx-fwd", "units": 60, "status": "open"}))  # fmt: skip
    with pytest.raises(SpecRefused, match="overlaps a declared holdout"):
        _freeze(db, kind="forward", card=_card(), spec=_spec(trade_rule=_tr(variant=2)))


@pytest.mark.parametrize("span", [{"start": "2026-10-19"}, {"start": "2026-10-19", "end": ""}])
def test_a_span_missing_its_end_still_refuses(span) -> None:
    rows = [{"stage": hunt.STAGE_FWD_CHARGE, "bar": json.dumps({"span": span})}]
    with pytest.raises(SpecRefused):
        hunt._spans(rows, hunt.STAGE_FWD_CHARGE, "span")


def test_a_validate_window_with_a_null_end_still_refuses() -> None:
    rows = [{"stage": hunt.STAGE_CHARGE,
             "bar": json.dumps({"window": {"start": "2026-10-10", "end": None}})}]  # fmt: skip
    with pytest.raises(SpecRefused):
        hunt._spans(rows, hunt.STAGE_CHARGE, "window")


def test_a_forward_look_on_an_open_span_counts_every_day_after_registration(
    calibrated, monkeypatch
) -> None:
    reg = T0 + timedelta(hours=94)  # 2026-10-19 16:00 UTC, TODAY
    _set_clock(monkeypatch, reg)
    book, truth = _book(50, seed=4, start_h=95)  # 10-19 .. 10-21
    late, truth_l = _book(50, seed=5, start_h=95 + 24 * 400)  # over a year on
    rule = _oracle({**truth, **truth_l})
    db = _fwd_db()
    spec = _spec()
    r = _freeze(db, kind="forward", spec=spec, card=_card(), rule=rule)
    v = hunt.forward_look(spec, _card(), rule, r, book=late,
                          read_outcomes=lambda: truth_l, db=db)  # fmt: skip
    assert v.passed and v.n_clusters == 50


def test_a_forward_cards_own_unrecorded_holdout_still_bounds_its_span(calibrated) -> None:
    """A card naming a window no record holds speaks for its own range: the span (today
    through the clock) may not read it, whether or not the ledger records it."""
    db = _Db(window=None)
    own = {
        **FWD_CARD,
        "window_id": "wx-own",
        "holdout": {"start": "2026-11-01", "end": "2026-11-10"},
    }
    with pytest.raises(SpecRefused, match="overlaps a declared holdout"):
        _freeze(db, kind="forward", card=own)
    assert db.hunt == []
