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
