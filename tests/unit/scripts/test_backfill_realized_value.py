"""Unit tests for ``scripts/backfill_realized_value.py``.

These exist because of a specific finding: the script's own agree/disagree check
constrains only ``sign(margin)``. Panel review (PR #2281) produced a mutation that
SURVIVES it —

    def _margin_for(...):
        if side == home:
            return 2 * (home_score - away_score)      # every sign preserved
        return 2 * (away_score - home_score)

— giving byte-identical output (same counts, same 20 MLB disagreements, same exit
code) with every written ``realized_value`` wrong by a factor of two. The independent
``audit_mlb_settled_outcomes.py`` cross-check is also sign-only, so it cannot catch it
either.

So these tests assert **exact magnitudes**, not just signs or truthiness. A test that
only checked ``margin > 0`` would reproduce the blind spot it is meant to close.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backfill_realized_value.py"


def _load():
    spec = importlib.util.spec_from_file_location("backfill_realized_value", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


# The script's own statement, normalised the way _StatefulDB.execute normalises
# it. DERIVED from the script rather than transcribed, so the accept-case below
# cannot drift away from what actually runs.
def _normalize(sql: str) -> str:
    """The double's view of a statement. ONE definition: the contract tests match
    against this too, so a case written with natural spacing or a newline cannot
    false-red against a double that would have accepted the real thing."""
    return " ".join(sql.split()).lower()


_SCRIPT_SQL_NORMALIZED = _normalize(mod._UPDATE_SQL)


# ── the six real NFL tickers in the ledger, with their real box scores ──────────
#
# Verified against ESPN on 2026-09-17. Kept as a GOLDEN fixture: if the ticker
# grammar, the away/home split, or the margin convention drifts, these break.
_GOLDEN = [
    # ticker,                        away, home, side, away_sc, home_sc, margin
    ("KXNFLGAME-26SEP10SFLAR-LAR", "SF", "LAR", "LAR", 27, 7, -20),
    ("KXNFLGAME-26SEP13MIALV-LV", "MIA", "LV", "LV", 13, 27, +14),
    ("KXNFLGAME-26SEP13NODET-DET", "NO", "DET", "DET", 30, 31, +1),
    ("KXNFLGAME-26SEP13NYJTEN-NYJ", "NYJ", "TEN", "NYJ", 23, 10, +13),
    ("KXNFLGAME-26SEP13TBCIN-CIN", "TB", "CIN", "CIN", 27, 33, +6),
    ("KXNFLGAME-26SEP14DENKC-DEN", "DEN", "KC", "DEN", 10, 31, -21),
]


@pytest.mark.parametrize("ticker,away,home,side,_as,_hs,_m", _GOLDEN)
def test_parse_nfl_ticker_splits_ambiguous_blobs(ticker, away, home, side, _as, _hs, _m):
    """``NODET`` is NO+DET and ``MIALV`` is MIA+LV — the split is not positional."""
    p = mod.parse_nfl_ticker(ticker)
    assert p is not None, f"{ticker} failed to parse"
    assert p["away"] == away
    assert p["home"] == home
    assert p["side"] == side


@pytest.mark.parametrize("ticker,away,home,side,away_sc,home_sc,margin", _GOLDEN)
def test_margin_is_exact_not_merely_signed(ticker, away, home, side, away_sc, home_sc, margin):
    """EXACT value. ``== margin``, never ``> 0`` — that is the whole point."""
    assert mod._margin_for(side, away, home, away_sc, home_sc) == margin


def test_margin_is_signed_from_the_contracts_named_team_both_ways():
    """Same game, the two contracts, exactly negated margins."""
    assert mod._margin_for("CIN", "TB", "CIN", 27, 33) == +6
    assert mod._margin_for("TB", "TB", "CIN", 27, 33) == -6


def test_margin_zero_is_a_tie_not_a_loss():
    assert mod._margin_for("NYJ", "NYJ", "TEN", 17, 17) == 0


def test_contract_settles_yes_exactly_when_margin_is_positive():
    """The identity the whole backfill rests on, stated as a test."""
    for _t, away, home, side, away_sc, home_sc, margin in _GOLDEN:
        m = mod._margin_for(side, away, home, away_sc, home_sc)
        named_team_won = (home_sc > away_sc) if side == home else (away_sc > home_sc)
        assert (m > 0) is named_team_won


def test_split_refuses_an_ambiguous_blob_rather_than_guessing():
    """Two valid splits must return None. Guessing is how a wrong event gets scored."""
    assert mod._split_nfl_blob("ZZQQ", "ZZ") is None  # neither half a team
    assert mod._split_nfl_blob("TBCIN", "SEA") is None  # side in neither half


def test_split_requires_both_halves_to_be_real_teams():
    assert mod._split_nfl_blob("TBXYZ", "TB") is None


def test_unparseable_tickers_return_none_not_a_partial_dict():
    for bad in (
        "KXNFLGAME-26SEP13TBCIN",  # no side suffix
        "KXMLBGAME-26SEP13TBCIN-CIN",  # wrong league prefix
        "KXNFLGAME-26XXX13TBCIN-CIN",  # bad month
        "",
    ):
        assert mod.parse_nfl_ticker(bad) is None


def test_espn_fetch_sends_no_user_agent():
    """Measured 2026-09-17: an explicit UA gets HTTP 403, urllib's default gets 200.

    A future 'add a polite User-Agent' cleanup turns every fetch into a 403, which the
    error path buckets as ``fetch_failed``. Pinning the absence here so the reason
    survives as a test and not only as a comment.
    """
    import inspect

    src = inspect.getsource(mod._EspnScoreboard.games_on)
    assert "User-Agent" not in src or "NO User-Agent" in src
    assert "urllib.request.Request(" not in src, (
        "urlopen must be called with the bare URL; a Request with headers reintroduces the 403"
    )


# ── driving _process_domain and main(), because the 19 tests above did not ──────
#
# Panel round 2 named three mutations that survived everything here:
#   * replace the agreement branch with an unconditional `counts["agree"] += 1`
#     -> partition still closes, exit 0 on a ledger that disagrees with the source
#   * delete `updates.append((0.0, pred_id))` from the tie path
#     -> ties certified "resolved" while nothing is written
#   * make `total_written += 1` unconditional
#     -> written+skipped never reconciled against attempted
# All three survived because nothing drove the consumer. These tests drive it.


class _FakeDB:
    """Minimal stand-in: `fetch_all` returns rows, `transaction` yields a fake conn."""

    def __init__(self, rows, rowcounts=None):
        self._rows = rows
        self._rowcounts = list(rowcounts or [])
        self.executed: list[tuple] = []

    def fetch_all(self, _sql, _params=None):
        return self._rows

    def transaction(self):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self

        return _cm()

    # the fake connection is the db itself
    def cursor(self):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self

        return _cm()

    def execute(self, _sql, params):
        self.executed.append(params)

    @property
    def rowcount(self):
        return self._rowcounts.pop(0) if self._rowcounts else 1


class _FakeSched:
    """Returns a scripted (status, game) per lookup."""

    def __init__(self, script):
        self._script = script

    def find(self, _day, _away, _home):
        return self._script.pop(0)


def _nfl_row(pred_id, outcome, rv=None, quar=False, cid="KXNFLGAME-26SEP13TBCIN-CIN"):
    # matches _SETTLED_SQL's column order after `side` was dropped
    return (pred_id, "m", 1, cid, outcome, rv, quar)


def _espn_game(away_sc, home_sc):
    return {
        "completed": True,
        "away": "TB",
        "home": "CIN",
        "away_score": away_sc,
        "home_score": home_sc,
    }


def _run(monkeypatch, rows, script):
    monkeypatch.setattr(mod, "_EspnScoreboard", lambda: _FakeSched(list(script)))
    return mod._process_domain("nfl", _FakeDB(rows), 0)


def test_a_disagreeing_row_is_counted_as_disagree_not_agree(monkeypatch):
    """Kills the 'unconditional agree' mutation: CIN won by 6, ledger says NO."""
    out = _run(monkeypatch, [_nfl_row("p1", False)], [("ok", _espn_game(27, 33))])
    assert out["counts"]["disagree"] == 1
    assert out["counts"].get("agree", 0) == 0
    assert len(out["disagreements"]) == 1
    assert out["disagreements"][0]["margin"] == 6


def test_an_agreeing_row_is_counted_as_agree(monkeypatch):
    out = _run(monkeypatch, [_nfl_row("p1", True)], [("ok", _espn_game(27, 33))])
    assert out["counts"]["agree"] == 1
    assert out["counts"].get("disagree", 0) == 0


def test_a_tie_writes_zero_and_is_resolved(monkeypatch):
    """Kills the 'delete updates.append' mutation: resolved implies a pending write."""
    out = _run(monkeypatch, [_nfl_row("p1", False)], [("ok", _espn_game(17, 17))])
    assert out["counts"]["tie"] == 1
    assert out["counts"]["resolved"] == 1
    assert out["updates"] == [(0.0, "p1")]


def test_a_yes_settled_contract_on_a_tie_is_a_disagreement(monkeypatch):
    """A level final cannot settle YES. This must not be absorbed by the tie bucket."""
    out = _run(monkeypatch, [_nfl_row("p1", True)], [("ok", _espn_game(17, 17))])
    assert out["counts"]["disagree"] == 1
    assert out["counts"].get("tie", 0) == 0
    assert out["updates"] == [(0.0, "p1")]


def test_a_null_outcome_is_its_own_bucket_not_a_tie(monkeypatch):
    out = _run(monkeypatch, [_nfl_row("p1", None)], [("ok", _espn_game(17, 17))])
    assert out["counts"]["outcome_null"] == 1
    assert out["counts"].get("tie", 0) == 0


def test_an_existing_value_is_never_overwritten(monkeypatch):
    out = _run(monkeypatch, [_nfl_row("p1", True, rv=6.0)], [])
    assert out["counts"]["already_present"] == 1
    assert out["updates"] == []


def test_quarantined_rows_are_counted_and_never_filtered(monkeypatch):
    """Kills the 'add a continue after the quarantined counter' mutation."""
    out = _run(monkeypatch, [_nfl_row("p1", False, quar=True)], [("ok", _espn_game(27, 33))])
    assert out["counts"]["quarantined_seen"] == 1
    assert out["counts"]["disagree"] == 1, "a quarantined row must still be checked"


@pytest.mark.parametrize("status", ["fetch_failed", "not_found", "ambiguous", "not_final"])
def test_every_unresolved_status_lands_in_its_own_bucket(monkeypatch, status):
    out = _run(monkeypatch, [_nfl_row("p1", True)], [(status, None)])
    assert out["counts"][status] == 1
    assert out["counts"].get("resolved", 0) == 0
    assert out["updates"] == []


def test_the_bucket_partition_closes_over_a_mixed_batch(monkeypatch):
    rows = [
        _nfl_row("p1", True),
        _nfl_row("p2", False),
        _nfl_row("p3", True),
        _nfl_row("p4", None),
        _nfl_row("p5", True, rv=1.0),
    ]
    script = [
        ("ok", _espn_game(27, 33)),  # agree
        ("ok", _espn_game(27, 33)),  # disagree
        ("ok", _espn_game(17, 17)),  # tie-with-YES -> disagree
        ("ok", _espn_game(17, 17)),  # outcome_null
    ]  # p5 short-circuits on already_present
    out = _run(monkeypatch, rows, script)
    c = out["counts"]
    unresolved = sum(
        v
        for k, v in c.items()
        if k
        not in {
            "settled",
            "already_present",
            "resolved",
            "agree",
            "disagree",
            "tie",
            "outcome_null",
            "quarantined_seen",
        }
    )
    g = c.get
    assert g("settled", 0) == g("already_present", 0) + g("resolved", 0) + unresolved
    assert g("resolved", 0) == g("tie", 0) + g("outcome_null", 0) + g("agree", 0) + g("disagree", 0)
    # and the shape is what the batch actually described, not merely self-consistent
    assert (g("settled"), g("already_present"), g("agree"), g("disagree"), g("outcome_null")) == (
        5,
        1,
        1,
        2,
        1,
    )


# ── driving main(): the exit-code matrix and the gate ORDERING ──────────────────
#
# Panel round 3 named three more surviving mutations, all with one root cause — nothing
# drove `main()`, so its exit contract and its gate/write ordering were enforced by
# reading alone:
#   * move `if unmeasured or starved: return 1` back ABOVE the write (re-creating the
#     round-2 defect: mutate the ledger, then declare the run BROKEN)
#   * `return 2 if total_disagree else 0` -> `return 0` (the script's most important
#     signal, "I measured and the ledger is wrong", silently becomes success)
#   * drop the `no_score` term from `unmeasured` (passes every test AND a production dry
#     run, because production currently holds zero `no_score` rows — it fails only when
#     the edge case finally appears)


class _RecordingDB:
    """Captures whether a write was ATTEMPTED, so gate ordering is testable."""

    def __init__(self):
        self.executed: list = []

    def transaction(self):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self

        return _cm()

    def cursor(self):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self

        return _cm()

    def execute(self, _sql, params):
        self.executed.append(params)

    rowcount = 1


def _result(domain="nfl", counts=None, updates=()):
    return {
        "domain": domain,
        "counts": dict(counts or {}),
        "disagreements": [],
        "updates": list(updates),
    }


def _main_with(monkeypatch, results, argv):
    """Run main() against canned _process_domain output and a recording DB."""
    import sibyl.db as sibyl_db

    db = _RecordingDB()
    monkeypatch.setattr(sibyl_db.SibylDatabase, "from_env", classmethod(lambda cls: db))
    it = iter(results)
    monkeypatch.setattr(mod, "_process_domain", lambda *a, **k: next(it))
    return mod.main(argv), db


_CLEAN = {"settled": 3, "resolved": 3, "agree": 3}
_DISAGREE = {"settled": 3, "resolved": 3, "agree": 2, "disagree": 1}


def test_a_clean_run_exits_zero(monkeypatch):
    rc, _ = _main_with(monkeypatch, [_result(counts=_CLEAN)], ["--domain", "nfl"])
    assert rc == 0


def test_a_disagreeing_run_exits_two_not_zero(monkeypatch):
    """Kills `return 2 if total_disagree else 0` -> `return 0`."""
    rc, _ = _main_with(monkeypatch, [_result(counts=_DISAGREE)], ["--domain", "nfl"])
    assert rc == 2, "a found disagreement is the whole point; it must not report success"


def test_a_failed_fetch_exits_one_not_zero(monkeypatch):
    counts = {"settled": 3, "resolved": 2, "agree": 2, "fetch_failed": 1}
    rc, _ = _main_with(monkeypatch, [_result(counts=counts)], ["--domain", "nfl"])
    assert rc == 1


def test_no_score_counts_as_unmeasured(monkeypatch):
    """Kills the 'drop the no_score term' mutation, which no production row exercises."""
    counts = {"settled": 3, "resolved": 2, "agree": 2, "no_score": 1}
    rc, _ = _main_with(monkeypatch, [_result(domain="mlb", counts=counts)], ["--domain", "mlb"])
    assert rc == 1, "a game called final carrying no score is a source failure, not an absence"


def test_a_domain_that_resolved_nothing_is_broken(monkeypatch):
    counts = {"settled": 3, "not_found": 3}
    rc, _ = _main_with(monkeypatch, [_result(counts=counts)], ["--domain", "nfl"])
    assert rc == 1


def test_a_truthful_absence_alone_does_not_break_the_run(monkeypatch):
    """`not_found` beside real verdicts is a measured absence, not a failure to measure."""
    counts = {"settled": 3, "resolved": 2, "agree": 2, "not_found": 1}
    rc, _ = _main_with(monkeypatch, [_result(counts=counts)], ["--domain", "nfl"])
    assert rc == 0


def test_a_broken_partition_exits_one_and_WRITES_NOTHING(monkeypatch):
    """Kills the 'move the gate above the write' mutation.

    The partition not closing means the accounting that produced `updates` is itself
    wrong, so the write must not be attempted at all — not merely reported afterwards.
    """
    counts = {"settled": 9, "resolved": 1, "agree": 1}  # 9 != 0 + 1 + 0
    rc, db = _main_with(
        monkeypatch, [_result(counts=counts, updates=[(1.0, "p1")])], ["--domain", "nfl", "--apply"]
    )
    assert rc == 1
    assert db.executed == [], "a run with untrustworthy accounting must not touch the ledger"


def test_an_incomplete_run_still_writes_its_resolved_rows_and_still_exits_one(monkeypatch):
    """The deliberate asymmetry: unmeasured does NOT block the write, but does set exit 1.

    Each resolved row's margin is correct regardless of another row's fetch failing, and
    the UPDATE is IS NULL-guarded, so partial progress is safe and re-runnable.
    """
    counts = {"settled": 3, "resolved": 2, "agree": 2, "fetch_failed": 1}
    rc, db = _main_with(
        monkeypatch, [_result(counts=counts, updates=[(1.0, "p1")])], ["--domain", "nfl", "--apply"]
    )
    assert rc == 1
    assert db.executed == [(1.0, "p1")], "resolved rows are still correct and must land"


# ── pinning the two fixes that round 4 found were unpinned ─────────────────────
#
# All three legs independently named the same residual: the substantive fixes in the
# last commit live in the only two regions with no behavioural coverage, so a careless
# revert reintroduces both with zero signal.
#   * `repr(data)` -> `sorted(data)` in the ESPN guard: the guard crashes on exactly the
#     payload it exists to catch (dicts are unorderable, TypeError is not in the except
#     tuple), and every test still passes
#   * delete the apply-failure try/except: the run dies with a bare traceback again


class _FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_a_top_level_json_array_becomes_fetch_failed_not_a_traceback(monkeypatch):
    """The payload shape this guard exists for must not kill the run.

    A JSON array of event OBJECTS is the realistic malformed shape, and it is the one
    that breaks `sorted()` — dicts are unorderable, so the guard's own error message
    raises TypeError, which is not in the except tuple.
    """
    import json as _json
    import urllib.request as _ur

    body = _json.dumps([{"id": "1"}, {"id": "2"}]).encode()
    monkeypatch.setattr(_ur, "urlopen", lambda *a, **k: _FakeResp(body))
    sb = mod._EspnScoreboard(pause=0.0)

    got = sb.games_on("2026-09-13")  # must NOT raise

    assert got is None, "a malformed payload is 'we do not know', not 'no games'"
    assert sb.errors and "2026-09-13" in sb.errors[0]
    assert sb.find("2026-09-13", "TB", "CIN")[0] == "fetch_failed"


def test_a_well_formed_empty_day_is_an_absence_not_a_failure(monkeypatch):
    """The other side of the same guard: `events: []` is a truthful answer."""
    import json as _json
    import urllib.request as _ur

    monkeypatch.setattr(
        _ur, "urlopen", lambda *a, **k: _FakeResp(_json.dumps({"events": []}).encode())
    )
    sb = mod._EspnScoreboard(pause=0.0)

    assert sb.games_on("2026-09-13") == []
    assert sb.errors == []
    assert sb.find("2026-09-13", "TB", "CIN")[0] == "not_found"


class _ExplodingDB(_RecordingDB):
    """A DB whose transaction blows up mid-apply."""

    def transaction(self):
        raise RuntimeError("connection reset mid-apply")


def test_an_apply_failure_exits_one_with_a_record_not_a_traceback(monkeypatch, tmp_path):
    """Pins the try/except: BROKEN on stderr, JSON written, exit 1 — by contract.

    Without the handler the run died with a bare traceback: no BROKEN line, no record,
    and exit 1 only by interpreter accident.
    """
    import sibyl.db as sibyl_db

    db = _ExplodingDB()
    monkeypatch.setattr(sibyl_db.SibylDatabase, "from_env", classmethod(lambda cls: db))
    counts = {"settled": 1, "resolved": 1, "agree": 1}
    monkeypatch.setattr(
        mod, "_process_domain", lambda *a, **k: _result(counts=counts, updates=[(1.0, "p1")])
    )
    out = tmp_path / "run.json"

    rc = mod.main(["--domain", "nfl", "--apply", "--json", str(out)])

    assert rc == 1
    assert out.exists(), "a run that failed mid-apply is the one whose record matters most"


# ── the RECURRING contract: what a timer needs that a hand-run never exercised ──
#
# This script was written to be run once by hand, and was. Measured on gmk 2026-09-20
# (psql, alpha_event_ledger grouped by settled_at::date in ET): 208 of 244 settled
# non-backtest NFL rows carried a realized_value, and the 36 that settled after the
# 2026-09-17 hand-run carried none. `deploy/systemd-user/sibyl-nfl-realized-value.*`
# makes the run daily, which puts weight on two properties nothing above touches,
# because nothing above ever runs the script TWICE over one ledger:
#
#   * a fully caught-up run must exit 0. `starved` is
#     `settled and not (resolved or already_present)`; drop the `or already_present`
#     term and a steady-state morning — every row already valued, nothing new to
#     derive — becomes exit 1, and the unit pages every day forever.
#   * a disagreement must be WRITTEN before it is reported, so exit 2 clears on the
#     next run instead of latching. `updates.append` sits ABOVE the agree/disagree
#     branch; move it into the agreeing arm and every disagreeing row stays NULL, is
#     re-derived tomorrow and re-pages — at which point `OnFailure=` on the unit is a
#     daily alarm rather than a finding.
#
# Both are claims about the SECOND run, so both tests call main() twice against one
# ledger that retains what the first run wrote.

_RV_COLUMN = 5  # (prediction_id, model_id, model_version, contract_id, outcome, rv, quar)


# The statement's whole shape, anchored. This is the gate: anything that is not
# this shape is a change to what the daily backfill writes.
#
# Tolerated on purpose, because round 2 added that tolerance to stop false reds
# on semantically identical SQL: whitespace anywhere `\s` appears, a table
# alias, qualified column references in the WHERE, the two predicates in either
# order, and a trailing semicolon.
#
# NOT tolerated on the SET target, and that asymmetry is load-bearing rather
# than an oversight: Postgres rejects a qualified target column outright
# (`UPDATE t AS l SET l.a = 1` -> `column "l" of relation "t" does not exist`,
# measured against the local server). Admitting a shape the database itself
# refuses is dead permissiveness, which is where the next hole lives.
#
# The qualifiers in the WHERE are admitted INDEPENDENTLY — `l.prediction_id`
# beside `m.realized_value` matches. Tying them to the declared alias needs a
# backreference and buys nothing: a qualifier naming no alias in scope is a
# Postgres error, not a silent semantic change.
_COL = r"(?:\w+\.)?"
_BY_ID = rf"{_COL}prediction_id\s*=\s*%s"
_UNSET = rf"{_COL}realized_value\s+is\s+null"
_UPDATE_CONTRACT = re.compile(
    r"update\s+alpha_event_ledger"
    # The optional table alias. `(?!set\b)` stops the alias swallowing the SET
    # keyword; dropping it admits only `... set set realized_value ...`, which
    # Postgres will not parse. Cheap insurance, deliberately without a reject
    # case: cases for unparseable SQL dilute the list.
    r"(?:\s+(?:as\s+)?(?!set\b)\w+)?"
    r"\s+set\s+realized_value\s*=\s*%s"
    rf"\s+where\s+(?:{_BY_ID}\s+and\s+{_UNSET}|{_UNSET}\s+and\s+{_BY_ID})"
    r"\s*;?"
)

# The contract's own accept/reject set, pinned. Without this, `_UPDATE_CONTRACT`
# is a single regex whose rot is SILENT: loosen it, drop an alternation branch,
# fat-finger a `?`, and all 55 tests stay green while the statement it is
# supposed to gate is free again. That is the same shape as the defect this
# whole file exists for — a measurement that lived only in prose — so the eleven
# spellings that were measured by hand are now cases.
_CONTRACT_ACCEPTS = [
    ("the statement as written", _SCRIPT_SQL_NORMALIZED),
    (
        "predicates reordered",
        "update alpha_event_ledger set realized_value = %s "
        "where realized_value is null and prediction_id = %s",
    ),
    (
        "no whitespace around =",
        "update alpha_event_ledger set realized_value=%s "
        "where prediction_id=%s and realized_value is null",
    ),
    (
        "table alias with qualified where-columns",
        "update alpha_event_ledger as l set realized_value = %s "
        "where l.prediction_id = %s and l.realized_value is null",
    ),
    (
        "implicit alias, no AS",
        "update alpha_event_ledger l set realized_value = %s "
        "where l.prediction_id = %s and l.realized_value is null",
    ),
    ("trailing semicolon", _SCRIPT_SQL_NORMALIZED + ";"),
]

# Rejections in two classes, because they fail for different reasons and a
# future reader needs to know which kind they are looking at.
_CONTRACT_REJECTS_WRONG_WRITE = [
    (
        "NOT before the guard, which inverts it and still contains its substring",
        "update alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s and not realized_value is null",
    ),
    (
        "IS NOT NULL, the same inversion spelled differently",
        "update alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s and realized_value is not null",
    ),
    (
        "NOT on the id predicate, which writes every other row",
        "update alpha_event_ledger set realized_value = %s "
        "where not prediction_id = %s and realized_value is null",
    ),
    (
        "OR instead of AND, the round-1 defect",
        "update alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s or realized_value is null",
    ),
    (
        "an extra conjunct, which silently narrows the backfill",
        "update alpha_event_ledger set realized_value = %s where prediction_id = %s "
        "and realized_value is null and prediction_id > 0",
    ),
    (
        "an extra SET target, a second write nobody asked for",
        "update alpha_event_ledger set realized_value = %s, quarantined = true "
        "where prediction_id = %s and realized_value is null",
    ),
    (
        "a different relation in the suffix family",
        "update alpha_event_ledger_backup set realized_value = %s "
        "where prediction_id = %s and realized_value is null",
    ),
    # ELISION, which the rest of this list does not cover. Substitution,
    # negation and extension are all here; deleting a predicate outright was
    # not, and that is the original regression this whole file exists for. Two
    # legs found it by loosening the WHERE alternation with one extra branch:
    # every other case below stays green while the guard-deleted statement
    # becomes legal again.
    (
        "the idempotency guard deleted — the regression this file exists for",
        "update alpha_event_ledger set realized_value = %s where prediction_id = %s",
    ),
    (
        "the id predicate deleted — every unset row in the ledger takes this value",
        "update alpha_event_ledger set realized_value = %s where realized_value is null",
    ),
    (
        "no WHERE at all — every row in the ledger takes this value",
        "update alpha_event_ledger set realized_value = %s",
    ),
    (
        "a literal id instead of a bind parameter, which writes to a fixed row",
        "update alpha_event_ledger set realized_value = %s "
        "where prediction_id = 42 and realized_value is null",
    ),
    (
        "a literal value instead of a bind parameter",
        "update alpha_event_ledger set realized_value = 0 "
        "where prediction_id = %s and realized_value is null",
    ),
    (
        "a different SET column, which leaves realized_value NULL forever",
        "update alpha_event_ledger set margin = %s "
        "where prediction_id = %s and realized_value is null",
    ),
    (
        "a different WHERE column on the id predicate",
        "update alpha_event_ledger set realized_value = %s "
        "where contract_id = %s and realized_value is null",
    ),
    (
        "a different column in the guard",
        "update alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s and margin is null",
    ),
    (
        "COALESCE on the written value",
        "update alpha_event_ledger set realized_value = coalesce(realized_value, %s) "
        "where prediction_id = %s and realized_value is null",
    ),
]

# Legal, semantically identical, and refused ON PURPOSE. Pinned as rejections so
# the redness is a recorded decision rather than an accident of the regex: each
# is a token-level edit to the relation or the predicate, which is exactly the
# class that should cost a human a glance. Widening the contract to admit one is
# fine — move its case up to _CONTRACT_ACCEPTS in the same commit.
_CONTRACT_REJECTS_ON_PURPOSE = [
    (
        "schema qualification (same relation under a fixed search_path)",
        "update public.alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s and realized_value is null",
    ),
    (
        "UPDATE ONLY (changes the write set once the table has children)",
        "update only alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s and realized_value is null",
    ),
    (
        "ISNULL, a valid non-standard Postgres spelling of IS NULL",
        "update alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s and realized_value isnull",
    ),
    (
        "a qualified SET target, which Postgres itself rejects",
        "update alpha_event_ledger as l set l.realized_value = %s "
        "where l.prediction_id = %s and l.realized_value is null",
    ),
    (
        "a leading CTE",
        "with t as (select 1) update alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s and realized_value is null",
    ),
    (
        "a trailing SQL comment (normalisation strips neither -- nor /* */)",
        "update alpha_event_ledger set realized_value = %s "
        "where prediction_id = %s and realized_value is null -- only unset rows",
    ),
    (
        "a cast on a bind parameter",
        "update alpha_event_ledger set realized_value = %s::numeric "
        "where prediction_id = %s and realized_value is null",
    ),
]


@pytest.mark.parametrize("why,sql", _CONTRACT_ACCEPTS, ids=[c[0] for c in _CONTRACT_ACCEPTS])
def test_the_update_contract_accepts_the_spellings_that_mean_the_same_thing(why, sql):
    assert _UPDATE_CONTRACT.fullmatch(_normalize(sql)), (
        f"the contract rejects {why}, which writes exactly what the script writes. "
        f"A false red here trains a reader to wave the real regression through. SQL: {sql!r}"
    )


@pytest.mark.parametrize(
    "why,sql",
    _CONTRACT_REJECTS_WRONG_WRITE + _CONTRACT_REJECTS_ON_PURPOSE,
    ids=[c[0] for c in _CONTRACT_REJECTS_WRONG_WRITE + _CONTRACT_REJECTS_ON_PURPOSE],
)
def test_the_update_contract_rejects_everything_else(why, sql):
    assert not _UPDATE_CONTRACT.fullmatch(_normalize(sql)), (
        f"the contract now admits {why}. If that was deliberate, move this case into "
        f"_CONTRACT_ACCEPTS and say why in the same commit; if it was not, the "
        f"contract has been loosened. SQL: {sql!r}"
    )


@pytest.mark.parametrize(
    "why,sql",
    [
        ("a statement merely CONTAINING the UPDATE", f"begin; {mod._UPDATE_SQL}"),
        ("something appended after it", f"{mod._UPDATE_SQL} and 1 = 1"),
        ("EXPLAIN in front of it", f"explain {mod._UPDATE_SQL}"),
    ],
    ids=["prefixed", "suffixed", "explained"],
)
def test_the_double_refuses_sql_that_merely_contains_the_update(why, sql):
    """The DOUBLE's anchoring, which the contract test above does not cover.

    The cases above exercise the regex object; this one exercises the call
    site. Measured: weakening `_StatefulDB.execute`'s `fullmatch` to `search`
    left all 66 tests green, because nothing drove the double with a statement
    that merely CONTAINS the contract. A double that accepts a prefixed or
    suffixed statement stands in for SQL that does more than the one write its
    idempotency argument rests on.
    """
    db = _StatefulDB([(1, "m", 1, "c", "yes", None, False)])
    with pytest.raises(AssertionError, match="no longer has the shape"):
        db.execute(sql, (1.0, 1))


class _StatefulDB:
    """A ledger that REMEMBERS what was written, so a second run sees the first.

    ``_RecordingDB`` captures the UPDATE parameters and discards them, which is enough
    to test one run's gate ordering and says nothing about the next one. This applies
    the update under the real ``AND realized_value IS NULL`` guard and reports the
    rowcount that guard produces, so "run it again tomorrow" becomes a question the
    tests can actually ask.
    """

    def __init__(self, rows):
        self._rows = [list(r) for r in rows]  # mutable: a write is visible to the next fetch
        self.executed: list = []
        self._rowcount = 0

    def fetch_all(self, _sql, _params=None):
        return [tuple(r) for r in self._rows]

    def transaction(self):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self

        return _cm()

    def cursor(self):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self

        return _cm()

    def execute(self, sql, params):
        # Read the SQL rather than discarding it. This double REIMPLEMENTS the
        # `AND realized_value IS NULL` guard in Python (see the loop below), so
        # without this assertion it simulates the guard's intent while the real
        # statement could say anything — measured: deleting that clause from the
        # script left all 44 tests green, because the double kept refusing the
        # overwrite on its own. That is also why an effect-level test against
        # THIS double cannot replace the check; only a real database can, and
        # that is a separate integration test.
        #
        # One anchored assertion, not a list of fragments. Fragment presence was
        # the previous design and it cannot pin polarity or clause attachment:
        # `AND NOT realized_value IS NULL` inverts the guard and CONTAINS the
        # substring a fragment looks for, so it passed every one of them. The
        # accept/reject set of `_UPDATE_CONTRACT` is pinned by
        # `test_the_update_contract_accepts_only_the_statements_it_should`,
        # which is what keeps this from rotting silently.
        normalized = _normalize(sql)
        assert _UPDATE_CONTRACT.fullmatch(normalized), (
            "the UPDATE no longer has the shape this double stands in for. Either it "
            "changed what gets written, which needs a human, or it is an equivalent "
            "spelling the contract does not yet allow, which is a deliberate widening "
            "with a case moved in the same commit. _CONTRACT_REJECTS_ON_PURPOSE lists "
            "the legal spellings refused on purpose; naming them here too would be a "
            "second copy that can drift. Neither is a reason to delete this line. "
            f"SQL: {sql!r}"
        )
        value, pred_id = params
        self.executed.append(params)
        self._rowcount = 0
        for row in self._rows:
            if row[0] == pred_id and row[_RV_COLUMN] is None:
                row[_RV_COLUMN] = value
                self._rowcount = 1
        return None

    @property
    def rowcount(self):
        return self._rowcount

    def values(self):
        return {row[0]: row[_RV_COLUMN] for row in self._rows}


def _main_against(monkeypatch, db, script, argv):
    """Drive the REAL _process_domain and main() against `db`, with ESPN scripted."""
    import sibyl.db as sibyl_db

    monkeypatch.setattr(sibyl_db.SibylDatabase, "from_env", classmethod(lambda cls: db))
    monkeypatch.setattr(mod, "_EspnScoreboard", lambda: _FakeSched(list(script)))
    return mod.main(argv)


def test_a_caught_up_run_writes_nothing_and_exits_zero(monkeypatch):
    """The steady state a daily timer spends almost every day in.

    The ESPN script is deliberately EMPTY: an already-valued row must short-circuit
    before any lookup, so a mutation that looks one up pops from an empty list and the
    run turns BROKEN rather than quietly costing a fetch per row per day.
    """
    db = _StatefulDB([_nfl_row("p1", True, rv=6.0), _nfl_row("p2", False, rv=-20.0)])

    rc = _main_against(monkeypatch, db, [], ["--domain", "nfl", "--apply"])

    assert rc == 0, "a ledger with nothing left to fill is measured and clean, not BROKEN"
    assert db.executed == [], "no row is left to write, so no UPDATE may be issued"
    assert db.values() == {"p1": 6.0, "p2": -20.0}, "a re-run must not disturb existing values"


def test_a_disagreement_is_written_so_the_next_run_is_clean(monkeypatch):
    """Exit 2 is a finding, not a latch — but only because the unit passes --apply.

    CIN beat TB 33-27, so the CIN contract's margin is +6 and it settled YES; the row
    records NO. Run one must report that (exit 2) AND store the +6. Run two must then
    classify the row `already_present` and exit 0, which is what makes
    ``OnFailure=sibyl-alert@%N.service`` on the unit a page per finding rather than a
    page per day.
    """
    db = _StatefulDB([_nfl_row("p1", False)])
    espn = [("ok", _espn_game(27, 33))]

    first = _main_against(monkeypatch, db, espn, ["--domain", "nfl", "--apply"])

    assert first == 2, "our outcome contradicts the box score; that is the finding"
    assert db.executed == [(6.0, "p1")], "the margin is +6 exactly, and it must be stored"
    assert db.values() == {"p1": 6.0}

    second = _main_against(monkeypatch, db, espn, ["--domain", "nfl", "--apply"])

    assert second == 0, "the same disagreement must not be re-reported tomorrow"
    assert db.executed == [(6.0, "p1")], "run two had nothing to write; the list is unchanged"


# ── the statements themselves, executed ──────────────────────────────────────────
#
# Every double above returns canned rows WHATEVER SQL it is handed, so `_SETTLED_SQL`
# was read by nothing. Round-7 panel, each run against the suite: deleting
# `AND NOT is_backtest`, deleting `AND settled_at IS NOT NULL`, swapping `outcome` and
# `realized_value` in the SELECT list, and adding `AND realized_value IS NULL` all
# left it green. The first two let the daily --apply run write margins into backtest
# or unsettled rows at exit 0; the third makes every row read `already_present`; the
# fourth makes every caught-up morning resolve nothing and page.
#
# A regex contract like `_UPDATE_CONTRACT` answers "is this the statement?" and took
# seven rounds to stop being wrong about spellings. This answers "what does the
# statement DO?" by running it: sqlite executes both statements as written, with the
# placeholder translated (`%s` -> `?`) and nothing else. The predicates used are plain
# SQL meaning the same in both engines; a statement that grows PG-only syntax raises
# here instead of passing, which is the safe direction.


class _SqliteLedger:
    """A ledger the script's own SELECT and UPDATE run against."""

    def __init__(self, rows):
        import sqlite3

        self._conn = sqlite3.connect(":memory:")
        self._conn.execute(
            "CREATE TABLE alpha_event_ledger (prediction_id TEXT PRIMARY KEY, model_id TEXT,"
            " model_version INTEGER, contract_id TEXT, outcome BOOLEAN, realized_value REAL,"
            " quarantined BOOLEAN, domain TEXT, settled_at TEXT, is_backtest BOOLEAN)"
        )
        self._conn.executemany(
            "INSERT INTO alpha_event_ledger VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
        )
        self._cur = None

    def fetch_all(self, sql, params=None):
        return self._conn.execute(sql.replace("%s", "?"), params or ()).fetchall()

    def transaction(self):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self

        return _cm()

    def cursor(self):
        return self.transaction()

    def execute(self, sql, params):
        self._cur = self._conn.execute(sql.replace("%s", "?"), params)

    @property
    def rowcount(self):
        return self._cur.rowcount

    def values(self):
        return dict(
            self._conn.execute("SELECT prediction_id, realized_value FROM alpha_event_ledger")
        )


_CID = "KXNFLGAME-26SEP13TBCIN-CIN"
_SETTLED_AT = "2026-09-14T04:00:00+00:00"


def _ledger_row(pred_id, *, rv=None, domain="nfl", settled_at=_SETTLED_AT, backtest=False):
    outcome = None if settled_at is None else True
    return (pred_id, "m", 1, _CID, outcome, rv, False, domain, settled_at, backtest)


def test_the_statements_select_the_live_settled_rows_and_write_only_the_unset_one(
    monkeypatch, tmp_path
):
    # ONE scripted ESPN lookup: a decoy that reaches the lookup pops an empty script
    # and turns the run BROKEN, so each decoy fails loudly, not only by its value.
    # CIN (home) beats TB 20-10: the CIN contract's margin is +10 and it settled YES.
    db = _SqliteLedger(
        [
            _ledger_row("live"),
            _ledger_row("valued", rv=3.0),
            _ledger_row("backtest", backtest=True),
            _ledger_row("unsettled", settled_at=None),
            _ledger_row("other_domain", domain="mlb"),
        ]
    )
    record = tmp_path / "run.json"

    rc = _main_against(
        monkeypatch,
        db,
        [("ok", _espn_game(10, 20))],
        ["--domain", "nfl", "--apply", "--json", str(record)],
    )

    assert rc == 0
    assert db.values() == {
        "live": 10.0,
        "valued": 3.0,
        "backtest": None,
        "unsettled": None,
        "other_domain": None,
    }
    import json as _json

    (result,) = _json.loads(record.read_text())
    # `settled == 2` is what sees a SELECT that also filters on realized_value.
    assert {k: result["counts"].get(k) for k in ("settled", "already_present", "agree")} == {
        "settled": 2,
        "already_present": 1,
        "agree": 1,
    }, result["counts"]


def test_a_caught_up_ledger_still_selects_its_rows_and_exits_zero(monkeypatch):
    # The steady state the daily timer lives in, against the REAL select: every row
    # already valued. A select that skipped valued rows would find none and page.
    db = _SqliteLedger([_ledger_row("p1", rv=6.0), _ledger_row("p2", rv=-20.0)])

    rc = _main_against(monkeypatch, db, [], ["--domain", "nfl", "--apply"])

    assert rc == 0, "a caught-up ledger is measured and clean, not BROKEN"
    assert db.values() == {"p1": 6.0, "p2": -20.0}


def test_a_populated_espn_day_maps_home_and_away_from_the_payload(monkeypatch):
    """No test parsed a game out of a real-shaped payload: the fetch tests cover a
    malformed body and an empty day, and every run test replaces the scoreboard with
    `_FakeSched`. So `homeAway == "home"` -> `"away"`, or `if True:`, survived (round
    7) — inverted margins written at exit 0. The fields are the ones `games_on`
    reads, scores as strings as ESPN sends them; home listed first as ESPN lists it.
    """
    import json as _json
    import urllib.request as _ur

    def competitor(home_away, abbr, score):
        return {"homeAway": home_away, "team": {"abbreviation": abbr}, "score": score}

    event = {
        "status": {"type": {"completed": True}},
        "competitions": [
            {"competitors": [competitor("home", "CIN", "20"), competitor("away", "TB", "10")]}
        ],
    }
    body = _json.dumps({"events": [event]}).encode()
    monkeypatch.setattr(_ur, "urlopen", lambda *a, **k: _FakeResp(body))
    sb = mod._EspnScoreboard(pause=0.0)

    assert sb.games_on("2026-09-13") == [
        {"completed": True, "home": "CIN", "home_score": 20, "away": "TB", "away_score": 10}
    ]
    assert sb.find("2026-09-13", "TB", "CIN")[0] == "ok"
