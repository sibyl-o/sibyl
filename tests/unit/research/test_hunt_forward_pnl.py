"""Forward P&L is STORED, hidden from the generator (dro 2026-10-24, "Store it, hide from
generator"; ADR-032 Amendment 2026-10-24).

* Every forward verdict row whose look COMPLETED (PASS, FAIL, a shortfall) records the
  look's own accounting in ``reason_detail``: ``gross_cents - fee_cents - slippage_cents
  == net_cents`` exactly, the fee the look's fills carry (``kalshi_fee_cents`` in
  ``run_rule``), and ``pnl_computed: true``. A crash (any path where the look did not
  complete) records NO P&L field and ``pnl_computed: false``.
* ``hunt.pnl_released(season_row, today_et)`` is the one release rule (fail closed): the
  season's ``clock_end`` strictly before today (ET), never a forward-only season.
* Every generator-facing reader projects an ALLOWLIST: the rendered prompt text
  (``recent_failures`` -> ``build_failed_block``) carries none of the P&L numbers or field
  names until the row's season clock has passed.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from fractions import Fraction
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.learning.synthesis_panel import build_failed_block
from sibyl.research import hunt, verdicts
from sibyl.research.hunt import Book, Fill
from unit.research.test_hunt import (
    FWD_CARD,
    REG,
    T0,
    _book,
    _buy_yes,
    _Db,
    _dom,
    _freeze,
    _oracle,
    _set_clock,
    _spec,
    no_sd_guard,
)

#: Every P&L key a computed forward row carries (pinned, in this order).
PNL_KEYS = (
    "gross_cents", "fee_cents", "slippage_cents", "net_cents", "n_trades", "n_clusters",
    "n_contracts", "mean_net_per_contract", "extract_sha256",
)  # fmt: skip


@pytest.fixture(autouse=True)
def _clock_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_clock(monkeypatch, REG)
    no_sd_guard(monkeypatch)


@pytest.fixture()
def calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


def _look(rule_of, *, book=None, read_source=None, db=None):
    """A forward look on REG's clock over 50 clusters after registration."""
    db = db or _Db(window=None)
    bk, truth = _book(50, seed=4, start_h=95)
    rule = rule_of(truth)
    r = _freeze(db, kind="forward", rule=rule)
    v = hunt.forward_look(_spec(), FWD_CARD, rule, r, book=book or bk,
                          read_outcomes=lambda: truth, db=db,
                          read_source=read_source)  # fmt: skip
    return v, db, bk, truth


def _verdict_detail(db: _Db) -> dict[str, Any]:
    (row,) = [r for r in db.hunt if r["stage"] == "forward"]
    return json.loads(row["reason_detail"])


def _expected(book: Book, truth: dict[str, str], rule) -> dict[str, int]:
    """The P&L recomputed here from the book itself (the trigger quote, size 1): an
    independent oracle, not the look's code."""
    gross = fee = slip = contracts = 0
    for d in book.decisions:
        (t,) = d.tickers
        snap = [s for s in book.snapshots[t] if s.observed_at <= d.decision_ts][-1]
        for ticker, side, size in rule([hunt.DecisionRow(d.decision_id, d.decision_ts,
                                                         d.cluster, t, snap, {})]):  # fmt: skip
            ask = snap.ask(side)[0]
            assert ask is not None
            gross += size * (100 * (truth[ticker] == side) - ask)
            fee += kalshi_fee_cents(ask, size)
            slip += size * 1
            contracts += size
    return {"gross_cents": gross, "fee_cents": fee, "slippage_cents": slip,
            "net_cents": gross - fee - slip, "n_contracts": contracts}  # fmt: skip


# ── (2) the writer: PASS and FAIL carry the look's own accounting ───────────────


def test_a_forward_fail_row_carries_the_pnl_and_the_identity_holds(calibrated) -> None:
    v, db, book, truth = _look(lambda truth: _buy_yes)
    assert v.public() == {"pass": False}
    d = _verdict_detail(db)
    assert d["pnl_computed"] is True
    assert {k: d[k] for k in PNL_KEYS if k != "extract_sha256"} == {
        **_expected(book, truth, _buy_yes),
        "n_trades": 50, "n_clusters": 50,
        "mean_net_per_contract": str(Fraction(_expected(book, truth, _buy_yes)["net_cents"], 50)),
    }  # fmt: skip
    assert d["gross_cents"] - d["fee_cents"] - d["slippage_cents"] == d["net_cents"]
    assert all(type(d[k]) is int for k in PNL_KEYS[:7])  # exact integer cents, no floats
    assert d["extract_sha256"] is None  # no v4 extract was read
    # the row is still the one value to its code and outcome
    (row,) = [r for r in db.hunt if r["stage"] == "forward"]
    assert (row["outcome"], row["reason_code"]) == ("FAIL", "HUNT_NON_PASS")


def test_a_forward_pass_row_carries_the_pnl(calibrated) -> None:
    v, db, book, truth = _look(_oracle)
    assert v.passed and v.n_clusters == 50
    d = _verdict_detail(db)
    rule = _oracle(truth)
    want = _expected(book, truth, rule)
    assert d["pnl_computed"] is True
    assert {k: d[k] for k in want} == want
    assert d["gross_cents"] - d["fee_cents"] - d["slippage_cents"] == d["net_cents"]
    assert (d["n_trades"], d["n_clusters"]) == (50, 50)
    assert d["mean_net_per_contract"] == str(Fraction(want["net_cents"], want["n_contracts"]))
    assert d["lb"] == v.lb  # the PASS row's own fields are unchanged


def test_the_v4_extract_sha_is_recorded_from_the_looks_source(calibrated) -> None:
    sha = "ab" * 32
    _v, db, _b, _t = _look(lambda truth: _buy_yes,
                           read_source=lambda: {"kind": "v4", "extract_sha256": sha})  # fmt: skip
    assert _verdict_detail(db)["extract_sha256"] == sha


def test_a_shortfall_is_a_computed_fail_with_its_pnl(calibrated) -> None:
    """A shortfall (fewer than n settled clusters) completed its computation: it is a
    computed non-PASS, so it carries the P&L of the clusters it counted."""
    db = _Db(window=None)
    bk, truth = _book(50, seed=4, start_h=95)
    rule = _oracle(truth)
    r = _freeze(db, kind="forward", rule=rule)
    short = Book.build(bk.decisions[:20], [s for v in bk.snapshots.values() for s in v])
    v = hunt.forward_look(_spec(), FWD_CARD, rule, r, book=short, read_outcomes=lambda: truth,
                          db=db)  # fmt: skip
    assert v.public() == {"pass": False}
    d = _verdict_detail(db)
    assert d["pnl_computed"] is True and (d["n_clusters"], d["n_trades"]) == (20, 20)
    assert d["net_cents"] == _expected(short, truth, rule)["net_cents"]


# ── a crash writes no P&L and pnl_computed false ───────────────────────────────


def _assert_crash_row(db: _Db) -> None:
    d = _verdict_detail(db)
    assert d["pnl_computed"] is False
    assert not set(PNL_KEYS) & set(d), d
    (row,) = [r for r in db.hunt if r["stage"] == "forward"]
    assert (row["outcome"], row["reason_code"]) == ("FAIL", "HUNT_NON_PASS")


def test_a_crash_building_the_book_writes_no_pnl(calibrated) -> None:
    def broken() -> Book:
        raise KeyError("cluster")

    v, db, _b, _t = _look(lambda truth: _buy_yes, book=broken)
    assert v.public() == {"pass": False}
    _assert_crash_row(db)


def test_a_crash_after_the_accounting_writes_no_pnl(calibrated, monkeypatch) -> None:
    """The bound raising AFTER the P&L was summed: the look did not complete, so none of
    what it had computed is written."""

    def boom(*a: Any, **k: Any) -> float:
        raise FloatingPointError("bound")

    monkeypatch.setattr(hunt, "live_bound", boom)
    v, db, _b, _t = _look(_oracle)
    assert v.public() == {"pass": False}
    _assert_crash_row(db)


def test_a_crash_reading_the_source_writes_no_pnl(calibrated) -> None:
    def broken() -> dict[str, Any]:
        raise OSError("extract")

    v, db, _b, _t = _look(_oracle, read_source=broken)
    assert v.public() == {"pass": False}
    _assert_crash_row(db)


def test_a_validate_row_is_unchanged(calibrated) -> None:
    """The amendment is forward-only: a validate verdict records no P&L and no flag."""
    from unit.research.test_hunt import CARD

    db = _Db()
    book, truth = _book(50, seed=3)
    r = _freeze(db)
    hunt.validate(_spec(), CARD, _buy_yes, r, holdout=book, read_holdout_outcomes=lambda: truth,
                  db=db)  # fmt: skip
    (row,) = [x for x in db.hunt if x["stage"] == "validate"]
    d = json.loads(row["reason_detail"])
    assert "pnl_computed" not in d and not set(PNL_KEYS) & set(d)


# ── the accounting, on sized fills (the fee is the fills' own, once per order) ─


def _fill(i: int, cluster: str, side: str, size: int, ask: int) -> Fill:
    return Fill(f"d{i}", cluster, f"T{i}", side, size, ask, kalshi_fee_cents(ask, size), 2)


def test_forward_pnl_is_the_looks_own_accounting_on_sized_fills() -> None:
    fills = [_fill(0, "a", "YES", 7, 40), _fill(1, "a", "NO", 3, 55), _fill(2, "b", "YES", 5, 9),
             _fill(3, "c", "YES", 4, 60), _fill(4, "b", "NO", 2, 70)]  # fmt: skip
    outcomes = {"T0": "YES", "T1": "YES", "T2": "NO", "T3": "YES"}  # T4 unsettled
    census: dict[str, int] = {}
    per = hunt.cluster_pnl(fills, outcomes, census)
    got = hunt.forward_pnl(fills, outcomes, ["a", "b"])  # c is not counted
    assert got["fee_cents"] == sum(kalshi_fee_cents(f.ask, f.size) for f in fills[:3])
    assert got["fee_cents"] != sum(kalshi_fee_cents(f.ask, 1) for f in fills[:3])
    assert got["net_cents"] == per["a"] + per["b"]
    assert got["gross_cents"] - got["fee_cents"] - got["slippage_cents"] == got["net_cents"]
    assert got["slippage_cents"] == 2 * (7 + 3 + 5)
    assert (got["n_trades"], got["n_clusters"], got["n_contracts"]) == (3, 2, 15)
    assert got["mean_net_per_contract"] == str(Fraction(got["net_cents"], 15))
    assert hunt.forward_pnl(fills, outcomes, [])["mean_net_per_contract"] is None


# ── (1) the release rule ───────────────────────────────────────────────────────

TODAY_ET = date(2026, 10, 24)


def _season(**detail: Any) -> dict[str, Any]:
    return {"stage": "season_open", "reason_detail": json.dumps(detail)}


@pytest.mark.parametrize(
    ("row", "released"),
    [
        (_season(season="s", clock_end="2026-10-23"), True),  # yesterday: passed
        (_season(season="s", clock_end="2026-10-24"), False),  # today: still open
        (_season(season="s", clock_end="2026-10-25"), False),
        (_season(season="s", clock_end=None, forward_only=True), False),  # never
        # a forward-only season never releases, even with a (malformed) past clock
        (_season(season="s", clock_end="2026-01-01", forward_only=True), False),
        (_season(season="s", clock_end="2026-01-01", forward_only="yes"), False),
        (_season(season="s"), False),  # no clock
        (_season(season="s", clock_end="23 Oct 2026"), False),  # malformed
        (_season(season="s", clock_end=20261023), False),
        ({"stage": "season_open", "reason_detail": "{not json"}, False),
        ({"stage": "window_open", "reason_detail": json.dumps({"clock_end": "2026-10-01"})},
         False),
        (None, False),  # no season row
        ({}, False),
    ],
    ids=["yesterday", "today", "tomorrow", "forward-only", "forward-only-past-clock",
         "forward-only-odd", "no-clock", "malformed", "not-a-string", "bad-json",
         "not-a-season", "missing", "empty"],
)  # fmt: skip
def test_pnl_released_is_the_strict_clock_and_fails_closed(row: Any, released: bool) -> None:
    assert hunt.pnl_released(row, TODAY_ET) is released


def test_pnl_released_reads_a_dict_detail_as_psycopg_returns_it() -> None:
    row = {"stage": "season_open", "reason_detail": {"season": "s", "clock_end": "2026-10-23"}}
    assert hunt.pnl_released(row, TODAY_ET) is True


def test_pnl_released_refuses_a_datetime_for_today() -> None:
    from datetime import datetime

    row = _season(season="s", clock_end="2026-10-23")
    assert hunt.pnl_released(row, datetime(2026, 10, 24, 1, 0)) is False  # type: ignore[arg-type]


# ── (3) the allowlist, pinned exactly ──────────────────────────────────────────


def test_the_generator_allowlist_is_exact_and_holds_no_pnl() -> None:
    assert verdicts.GENERATOR_REASON_DETAIL_FIELDS == (
        "generator_fingerprint", "window", "holdout",
    )  # fmt: skip
    assert verdicts.FORWARD_PNL_FIELDS == PNL_KEYS
    assert verdicts.PNL_COMPUTED == "pnl_computed"
    hidden = set(verdicts.FORWARD_PNL_FIELDS) | {verdicts.PNL_COMPUTED}
    assert not hidden & set(verdicts.GENERATOR_REASON_DETAIL_FIELDS)
    # ADR-032 Amendment 2026-10-29 (1): a validate's holdout_read is never generator-facing
    assert hunt.HOLDOUT_READ == "holdout_read"
    assert hunt.HOLDOUT_READ not in verdicts.GENERATOR_REASON_DETAIL_FIELDS
    assert hunt.HOLDOUT_READ not in verdicts.generator_reason_detail(
        {hunt.HOLDOUT_READ: {"n_files": 3}}, released=True
    )


def test_generator_reason_detail_projects_the_allowlist() -> None:
    d = {"generator_fingerprint": "g" * 64, "net_cents": 5, "pnl_computed": True, "lb": 1.0,
         "charge_verdict_id": 3, "size_unverified": True}  # fmt: skip
    assert verdicts.generator_reason_detail(d, released=False) == {
        "generator_fingerprint": "g" * 64
    }
    assert verdicts.generator_reason_detail(d, released=True) == {
        "generator_fingerprint": "g" * 64, "net_cents": 5, "pnl_computed": True,
    }  # fmt: skip


# ── (4) the rendered generator prompt: recent_failures -> build_failed_block ────

SEED = {"gross_cents": 1234567, "fee_cents": 24680, "slippage_cents": 13579,
        "net_cents": 987654, "n_trades": 4321, "n_clusters": 2468, "n_contracts": 97531,
        "mean_net_per_contract": "987654/97531", "extract_sha256": "5e" * 32}  # fmt: skip
# the identity holds on the seeded row too (a fixture that models the source)
SEED["gross_cents"] = SEED["net_cents"] + SEED["fee_cents"] + SEED["slippage_cents"]


class _ArchiveDb:
    """``fetch_all_dicts`` over a fixed archive: the failure read and the release read."""

    def __init__(self, *, clock_end: Any, forward_only: bool = False, crash: bool = False):
        fwd_detail: dict[str, Any] = {
            "charge_verdict_id": 11, "generator_fingerprint": "a" * 64,
            **({"pnl_computed": False} if crash else {**SEED, "pnl_computed": True}),
        }  # fmt: skip
        season: dict[str, Any] = {"season": "wx-27", "clock_end": clock_end}
        if forward_only:
            season["forward_only"] = True
        self.ledger = [
            {"verdict_id": 5, "domain": "weather", "stage": "season_open",
             "reason_detail": season},
            {"verdict_id": 11, "domain": "weather", "stage": "forward_charge",
             "reason_detail": {"season": "wx-27", "alpha": 0.03, "n": 50}},
            {"verdict_id": 12, "domain": "weather", "stage": "forward",
             "reason_detail": fwd_detail},
        ]  # fmt: skip
        self.queries: list[tuple[str, Any]] = []

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        self.queries.append((query, params))
        if query is verdicts._SELECT_HUNT_RELEASE:
            return [dict(r) for r in self.ledger]
        return [{
            "subject_fingerprint": "f" * 64, "verdict_id": 12, "subject_id": "wx-fwd-idea",
            "subject_kind": "hunt_spec", "domain": "weather", "outcome": "FAIL",
            "reason_code": "HUNT_NON_PASS", "stage": "forward", "regime_label": None,
            "n_seen": 1, "last_decided_at": "2026-10-20",
        }]  # fmt: skip


def _prompt(db: _ArchiveDb, today: date = TODAY_ET) -> str:
    failures, stats = verdicts.recent_failures(db, today=today)
    return build_failed_block(failures, stats)


def _assert_no_pnl(text: str) -> None:
    for v in SEED.values():
        assert str(v) not in text, (v, text)
    for k in (*verdicts.FORWARD_PNL_FIELDS, verdicts.PNL_COMPUTED, "gross", "fee", "slippage"):
        assert k not in text, (k, text)


@pytest.mark.parametrize(
    "db",
    [_ArchiveDb(clock_end="2026-10-24"), _ArchiveDb(clock_end="2027-03-31"),
     _ArchiveDb(clock_end=None, forward_only=True),
     _ArchiveDb(clock_end="2026-10-01", forward_only=True)],
    ids=["clock-today", "clock-future", "forward-only", "forward-only-past-clock"],
)  # fmt: skip
def test_the_rendered_failure_block_carries_no_unreleased_pnl(db: _ArchiveDb) -> None:
    text = _prompt(db)
    assert "wx-fwd-idea" in text and "HUNT_NON_PASS" in text  # the row IS shown, as one bit
    _assert_no_pnl(text)
    (summary,), _ = verdicts.recent_failures(db, today=TODAY_ET)
    assert summary.reason_detail == {"generator_fingerprint": "a" * 64}


def test_the_failure_block_shows_the_pnl_once_the_clock_has_passed() -> None:
    """The positive control: the same row, its season clock yesterday."""
    text = _prompt(_ArchiveDb(clock_end="2026-10-23"))
    assert "987654" in text
    assert str(SEED["gross_cents"]) in text and "24680" in text and "13579" in text


def test_a_released_crash_says_the_look_did_not_complete() -> None:
    text = _prompt(_ArchiveDb(clock_end="2026-10-23", crash=True))
    assert "did not complete" in text
    _assert_no_pnl(text.replace("did not complete", ""))
    unreleased = _prompt(_ArchiveDb(clock_end="2026-10-24", crash=True))
    assert "did not complete" not in unreleased  # a crash is a FAIL to the generator


def test_an_unreadable_release_read_releases_nothing() -> None:
    db = _ArchiveDb(clock_end="2026-10-23")

    def fail_release(query: str, params: Any = None) -> list[dict[str, Any]]:
        if query is verdicts._SELECT_HUNT_RELEASE:
            raise RuntimeError("PG down")
        return _ArchiveDb.fetch_all_dicts(db, query, params)

    db.fetch_all_dicts = fail_release  # type: ignore[method-assign]
    text = _prompt(db)
    assert "wx-fwd-idea" in text  # the failure is still shown (fail-soft)
    _assert_no_pnl(text)


def test_a_season_the_charge_does_not_name_releases_nothing() -> None:
    db = _ArchiveDb(clock_end="2026-10-23")
    db.ledger[1]["reason_detail"] = {"season": "wx-other"}
    _assert_no_pnl(_prompt(db))


def test_the_release_read_is_read_only_and_the_failure_sql_reads_no_detail() -> None:
    db = _ArchiveDb(clock_end="2026-10-23")
    _prompt(db)
    (main, _), (release, params) = db.queries
    assert "reason_detail" not in main  # the failure read projects named columns only
    assert release.lstrip().upper().startswith("SELECT")
    for word in ("INSERT", "UPDATE", "DELETE"):
        assert word not in release.upper()
    assert params[0] == verdicts.HUNT_SUBJECT_KIND and params[2] == [12]


def test_no_hunt_forward_row_means_no_release_read() -> None:
    class _Plain(_ArchiveDb):
        def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
            rows = super().fetch_all_dicts(query, params)
            return [{**r, "stage": "validate"} for r in rows]

    db = _Plain(clock_end="2026-10-23")
    _prompt(db)
    assert len(db.queries) == 1


# ── the operator read still sees the fields ────────────────────────────────────


def test_the_operator_ledger_read_sees_the_pnl(calibrated) -> None:
    """``hunt._read_ledger`` (the hunt's own, operator-facing ledger read; ``look_reader``
    and ``sibyl doctor``-style SQL read the same rows) is not filtered."""
    _v, db, _b, _t = _look(lambda truth: _buy_yes)
    with db.transaction() as conn, conn.cursor() as cur:
        rows = hunt._read_ledger(cur, _dom())
    (fwd,) = [r for r in rows if r["stage"] == "forward"]
    d = hunt._json_field(fwd["reason_detail"])
    assert d["pnl_computed"] is True and set(PNL_KEYS) <= set(d)


def test_today_defaults_to_the_hunt_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """recent_failures with no ``today`` uses the hunt's ET day (hunt.hunt_today)."""
    _set_clock(monkeypatch, T0 + timedelta(days=9))  # 2026-10-24 ET
    assert hunt.hunt_today() == TODAY_ET
    assert "987654" not in build_failed_block(
        verdicts.recent_failures(_ArchiveDb(clock_end="2026-10-24"))[0]
    )
    assert "987654" in build_failed_block(
        verdicts.recent_failures(_ArchiveDb(clock_end="2026-10-23"))[0]
    )
