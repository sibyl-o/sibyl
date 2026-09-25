"""Real Postgres: a quarantined ledger row is not a live game (#2333).

Two consumers read an MLB model's settled live window straight from
``alpha_event_ledger``: the ADR-025 live-secondary check
(``scripts/check_mlb_live_secondary.py``, which the release criteria's M4 parses
for its ``VERDICT:`` line) and the sports-promotion min-incumbent-window
precondition (``sports_promotion._count_incumbent_live_games``). Neither carried
the migration-052 predicate, so a row flagged as unfit for measurement was
scored (M4) and counted (the precondition).

WHY A REAL SERVER. The property under test is a WHERE clause. The unit suites'
fakes return rows whatever the SQL says, so no fake can tell a query that filters
from one that does not; only a live planner evaluating the predicate can.

THE SHAPE COMES FROM THE MEASUREMENT. On gmk (2026-09-25 15:41:26Z, read-only),
``mlb_20260712``'s window held 9 wrong-day-quarantined games whose recorded
outcome flattered the candidate (market delta +0.0139 with them, +0.0270
without). The seeded rows below exaggerate that shape until it flips a verdict,
so the test can see it. That exaggeration is constructed, and each red case is
paired with a CONTROL: the same rows unquarantined. The control passes on
today's code, which proves the flattering rows are real pre-game forecasts that
the reducer keeps, rather than rows the fix merely appears to drop.

WHAT IS CONSTRUCTED: every row. Nothing here is a gmk row. The model ids are
unique per test and deleted in teardown, and the quarantine reason is this
file's own, so a table-global quarantine suite's reason-keyed snapshot never
sees these rows.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_mlb_live_secondary.py"


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("_m4_quarantine_integ", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


m4 = _load_script()

REASON = "itest #2333: wrong-day settlement (constructed)"
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

#: The candidate's first 19 games: quarantined, and they FLATTER it. The recorded
#: outcome agrees with the model (0.9) and contradicts the market (30c YES), so the
#: model Brier is 0.01 against the market's 0.49.
FLATTERING = {"p": 0.9, "outcome": True, "yes_cents": 30}
#: Its next 19 games: clean, and the model is worse than the market (Brier 0.25
#: against 0.01). The fixed verdict comes from these alone.
HONEST = {"p": 0.5, "outcome": True, "yes_cents": 90}
N_EACH = 19  # the forward gate's first checkpoint, FORWARD_CHECKPOINTS[0]

_INSERT = (
    "INSERT INTO alpha_event_ledger ("
    "  prediction_id, model_id, model_version, domain, strategy, contract_id, "
    "  event_ticker, predicted_prob, predicted_at, market_price_cents, side, side_known, "
    "  is_backtest, settled_at, outcome, quarantined, quarantine_reason"
    ") VALUES (%s, %s, %s, %s, 'sports_ml', %s, %s, %s, %s, %s, 'yes', TRUE, FALSE, %s, %s, %s, %s)"
)


def _mlb_game(day: date) -> tuple[str, datetime]:
    """(event_ticker, predicted_at) for a 14:10 ET LAA@MIN game on ``day``.

    14:10 EDT is 18:10 UTC, so a 12:00 UTC prediction is pre-game and the reducer
    keeps it."""
    ticker = f"KXMLBGAME-{day:%y}{_MONTHS[day.month - 1]}{day:%d}1410LAAMIN"
    return ticker, datetime(day.year, day.month, day.day, 12, tzinfo=UTC)


def _nhl_game(day: date) -> tuple[str, datetime]:
    ticker = f"KXNHLGAME-{day:%y}{_MONTHS[day.month - 1]}{day:%d}BOSTOR"
    return ticker, datetime(day.year, day.month, day.day, 12, tzinfo=UTC)


#: One contract per game unless a test asks for both sides.
_DEFAULT_TEAM = {"mlb": ("LAA",), "nhl": ("BOS",)}
#: ``reason`` default: the flag and the reason paired, as every quarantine script writes
#: them. A test passes an explicit reason to DECOUPLE them (the DB has no CHECK pairing
#: the two, and the flag is the source of truth).
_PAIRED = object()


class _Seeder:
    """Inserts rows for unique model ids and deletes them all in teardown."""

    def __init__(self, db) -> None:
        self.db = db
        self.models: list[str] = []

    def model(self, tag: str, *, domain: str, version: int) -> str:
        model_id = f"__itest_quar2333_{tag}_{uuid.uuid4().hex[:8]}"
        self.db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, %s, %s, '/tmp/itest-2333', 'candidate')",
            (model_id, domain, version),
        )
        self.models.append(model_id)
        return model_id

    def games(
        self,
        model_id: str,
        version: int,
        first_day: date,
        n: int,
        *,
        p: float,
        outcome: bool,
        yes_cents: int,
        quarantined: bool,
        domain: str = "mlb",
        in_play: bool = False,
        reason: object = _PAIRED,
        teams: tuple[str, ...] | None = None,
    ) -> None:
        make = _mlb_game if domain == "mlb" else _nhl_game
        why = (REASON if quarantined else None) if reason is _PAIRED else reason
        for i in range(n):
            ticker, predicted_at = make(first_day + timedelta(days=i))
            if in_play:
                predicted_at += timedelta(hours=8)  # 20:00 UTC, after the 18:10 UTC start
            for team in teams or _DEFAULT_TEAM[domain]:
                self.db.execute(
                    _INSERT,
                    (
                        str(uuid.uuid4()), model_id, version, domain, f"{ticker}-{team}", ticker,
                        p, predicted_at, yes_cents, predicted_at + timedelta(days=1), outcome,
                        quarantined, why,
                    ),
                )  # fmt: skip

    def cleanup(self) -> None:
        if self.models:
            self.db.execute(
                "DELETE FROM alpha_event_ledger WHERE model_id = ANY(%s)", (self.models,)
            )
            self.db.execute("DELETE FROM model_registry WHERE model_id = ANY(%s)", (self.models,))


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase

        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
        pytest.skip(f"devdb unavailable: {exc}")
    has = inst.fetch_one(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'alpha_event_ledger' AND column_name = 'quarantined'"
    )[0]
    if not has:
        pytest.skip("migration 052 not applied on the dev DB")
    return inst


@pytest.fixture
def seed(db):
    s = _Seeder(db)
    try:
        yield s
    finally:
        s.cleanup()


# ── the live-secondary check (M4) ──────────────────────────────────────────────

CAND_VERSION = 3


def _seed_m4(
    seed: _Seeder, *, quarantine_flattering: bool, decoupled: bool = False
) -> tuple[str, str]:
    """A candidate whose first 19 games flatter it, then 19 honest games, and an
    incumbent with two good games before either (the default baseline's window).

    ``decoupled``: the flattering rows are flagged WITHOUT a reason, and the honest
    rows carry a reason WITHOUT the flag. The flag must decide both."""
    cand = seed.model("cand", domain="mlb", version=CAND_VERSION)
    inc = seed.model("inc", domain="mlb", version=CAND_VERSION)
    seed.games(
        cand, CAND_VERSION, date(2026, 7, 1), N_EACH, **FLATTERING,
        quarantined=quarantine_flattering, **({"reason": None} if decoupled else {}),
    )  # fmt: skip
    seed.games(
        cand, CAND_VERSION, date(2026, 7, 1 + N_EACH), N_EACH, **HONEST, quarantined=False,
        **({"reason": REASON} if decoupled else {}),
    )  # fmt: skip
    seed.games(inc, CAND_VERSION, date(2026, 6, 20), 2, **FLATTERING, quarantined=False)
    return cand, inc


def _baseline_args(baseline: str, inc: str) -> list[str]:
    """The release criteria's M4 runs ``--baseline market`` or ``--baseline forward``;
    the default (incumbent) baseline reads the other fetch."""
    if baseline == "market":
        return ["--baseline", "market", "--n-target", "2", "--tolerance", "0.01",
                "--brier-ceiling", "0.25"]  # fmt: skip
    if baseline == "forward":
        return ["--baseline", "forward"]
    return ["--incumbent", inc, "--n-target", "2"]


def _run_m4(monkeypatch, capsys, cand: str, extra: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["check_mlb_live_secondary.py", "--candidate", cand, *extra])
    rc = m4.main()
    out = capsys.readouterr().out
    # The release criteria's parse, verbatim in effect:
    # sed -n 's/^[[:space:]]*VERDICT: //p'
    verdicts = re.findall(r"^[ \t]*VERDICT: (.*)$", out, re.MULTILINE)
    assert len(verdicts) == 1, out
    return rc, verdicts[0], out


def _candidate_counts(out: str) -> tuple[int, int]:
    """(pre-game games, settled rows fetched) from the candidate line."""
    m = re.search(
        r"candidate: \S+ v\d+ — (\d+) pre-game forecast GAMES \(from (\d+) settled rows", out
    )
    assert m, out
    return int(m.group(1)), int(m.group(2))


@pytest.mark.parametrize(
    ("baseline", "verdict", "rc"),
    [("market", "FAIL", 2), ("forward", "FAIL", 2), ("incumbent", "REGRESSION", 2)],
)
def test_a_quarantined_row_cannot_move_the_verdict(
    seed, monkeypatch, capsys, baseline, verdict, rc
):
    """RED on the unfiltered fetch: the quarantined games are scored, the candidate
    reads PASS / ACCUMULATING / PASS, and the script exits 0."""
    cand, inc = _seed_m4(seed, quarantine_flattering=True)
    got_rc, got_verdict, out = _run_m4(monkeypatch, capsys, cand, _baseline_args(baseline, inc))
    assert (got_verdict, got_rc) == (verdict, rc), out
    # The fetch itself excludes them: 19 rows reach the reducer, not 38.
    assert _candidate_counts(out) == (N_EACH, N_EACH)


@pytest.mark.parametrize(
    ("baseline", "verdict", "rc"),
    [("market", "FAIL", 2), ("forward", "FAIL", 2), ("incumbent", "REGRESSION", 2)],
)
def test_the_flag_not_the_reason_takes_a_row_out_of_m4(
    seed, monkeypatch, capsys, baseline, verdict, rc
):
    """The flag is the source of truth (migration 052), and nothing in the schema
    pairs it with ``quarantine_reason``. A flagged row with no reason is excluded,
    and an unflagged row carrying a stale reason is scored. A filter keyed on the
    reason instead of the flag scores the flattering rows and drops the honest
    ones."""
    cand, inc = _seed_m4(seed, quarantine_flattering=True, decoupled=True)
    got_rc, got_verdict, out = _run_m4(monkeypatch, capsys, cand, _baseline_args(baseline, inc))
    assert (got_verdict, got_rc) == (verdict, rc), out
    assert _candidate_counts(out) == (N_EACH, N_EACH)


@pytest.mark.parametrize(
    ("baseline", "verdict"),
    [("market", "PASS"), ("forward", "ACCUMULATING"), ("incumbent", "PASS")],
)
def test_control_the_same_rows_unquarantined_do_move_it(
    seed, monkeypatch, capsys, baseline, verdict
):
    """CONTROL (passes before and after the fix): unquarantined, the flattering
    rows are real pre-game forecasts that the reducer keeps and the evaluator
    scores. Without this, the red case above could pass for a reason unrelated
    to quarantine (a ticker the reducer cannot parse, an in-play timestamp)."""
    cand, inc = _seed_m4(seed, quarantine_flattering=False)
    got_rc, got_verdict, out = _run_m4(monkeypatch, capsys, cand, _baseline_args(baseline, inc))
    assert (got_verdict, got_rc) == (verdict, 0), out
    assert _candidate_counts(out) == (2 * N_EACH, 2 * N_EACH)


# ── the sports-promotion min-incumbent-window precondition ─────────────────────

INC_VERSION = 1  # the json registry entry below is version 1
THRESHOLD = 3
PROD = {"win_accuracy": 0.561, "win_auc": 0.564, "win_brier": 0.246}
CAND_WINS = {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.244}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    from sibyl.models.registry import ModelRegistry

    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.delenv("SIBYL_SPORTS_MIN_INCUMBENT_LIVE_N", raising=False)
    return ModelRegistry(path=tmp_path / "models" / "registry.json")


def _entry(tmp_path, model_id: str, domain: str, status: str, metrics: dict):
    import json

    from sibyl.models.registry import ModelEntry

    mdir = tmp_path / "models" / model_id
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "win_prob_model.json").write_text(json.dumps({"dummy": True}))
    return ModelEntry(
        model_id=model_id, domain=domain, version=INC_VERSION, path=str(mdir), status=status,
        trained_at="2026-08-01T00:00:00Z", registered_at="2026-08-01T00:00:00Z",
        n_features=0, n_val=500, metrics=metrics,
    )  # fmt: skip


def _gate(tmp_path, registry, domain: str, incumbent: str):
    """Drive the real gate with the REAL counter (no ``incumbent_live_counter``)."""
    from sibyl.autopilot.sports_promotion import auto_promote_domain

    cand = f"{domain}_cand_{uuid.uuid4().hex[:6]}"
    registry.register(_entry(tmp_path, incumbent, domain, "production", PROD))
    registry.register(_entry(tmp_path, cand, domain, "experimental", CAND_WINS))
    return auto_promote_domain(
        domain, candidate_id=cand, registry=registry, dry_run=True,
        min_incumbent_live_n=THRESHOLD,
    )  # fmt: skip


@pytest.mark.parametrize("domain", ["mlb", "nhl"])
def test_the_precondition_counts_only_clean_games(tmp_path, registry, seed, domain):
    """RED on the unfiltered counts: 2 clean + 3 quarantined games read as 5 >= 3,
    and a candidate displaces an incumbent whose window holds only 2 real games.
    ``mlb`` exercises the reduced path, ``nhl`` the COUNT(DISTINCT) path. The
    counts are unequal so an INVERTED predicate (3 >= 3, promote) dies here too."""
    inc = seed.model("prod", domain=domain, version=INC_VERSION)
    seed.games(inc, INC_VERSION, date(2026, 7, 1), 2, **HONEST, quarantined=False, domain=domain)
    seed.games(inc, INC_VERSION, date(2026, 7, 3), 3, **HONEST, quarantined=True, domain=domain)
    d = _gate(tmp_path, registry, domain, inc)
    assert d.promote is False, d.reason
    assert f"has only 2 clean settled live games (< {THRESHOLD})" in d.reason


@pytest.mark.parametrize("domain", ["mlb", "nhl"])
def test_the_flag_not_the_reason_decides_the_count(tmp_path, registry, seed, domain):
    """1 clean game + 1 unflagged game with a stale reason (counted) + 3 flagged games
    with no reason (excluded) = 2 clean games, which holds. A reason-keyed filter
    reads 4 and promotes; a filter on both reads 1."""
    inc = seed.model("prod", domain=domain, version=INC_VERSION)
    seed.games(inc, INC_VERSION, date(2026, 7, 1), 1, **HONEST, quarantined=False, domain=domain)
    seed.games(
        inc, INC_VERSION, date(2026, 7, 2), 1, **HONEST, quarantined=False, reason=REASON,
        domain=domain,
    )  # fmt: skip
    seed.games(
        inc, INC_VERSION, date(2026, 7, 3), 3, **HONEST, quarantined=True, reason=None,
        domain=domain,
    )  # fmt: skip
    d = _gate(tmp_path, registry, domain, inc)
    assert d.promote is False, d.reason
    assert f"has only 2 clean settled live games (< {THRESHOLD})" in d.reason


@pytest.mark.parametrize(("domain", "teams"), [("mlb", ("LAA", "MIN")), ("nhl", ("BOS", "TOR"))])
def test_both_contracts_of_one_game_are_one_game(seed, domain, teams):
    """A binary game lists TWO contracts under one event_ticker. The count is of
    GAMES: nhl by COUNT(DISTINCT event_ticker), mlb by the reducer's per-event
    dedup (the mlb leg is a control for the same property on the other path)."""
    from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

    inc = seed.model("prod", domain=domain, version=INC_VERSION)
    seed.games(
        inc, INC_VERSION, date(2026, 7, 1), 1, **HONEST, quarantined=False, domain=domain,
        teams=teams,
    )  # fmt: skip
    assert _count_incumbent_live_games(domain, inc, INC_VERSION) == 1


@pytest.mark.parametrize("domain", ["mlb", "nhl"])
def test_control_clean_games_alone_satisfy_the_precondition(tmp_path, registry, seed, domain):
    """CONTROL (passes before and after the fix): with enough clean games the
    precondition does not bind, so the hold above comes from the count."""
    inc = seed.model("prod", domain=domain, version=INC_VERSION)
    seed.games(
        inc, INC_VERSION, date(2026, 7, 1), THRESHOLD, **HONEST, quarantined=False, domain=domain
    )
    d = _gate(tmp_path, registry, domain, inc)
    assert d.promote is True, d.reason


def test_an_incumbent_whose_every_row_is_quarantined_has_no_window_to_protect(
    tmp_path, registry, seed
):
    """RED, and the one direction the fix LOOSENS: unfiltered, 2 quarantined
    games read as a window mid-accrual (0 < 2 < 3) and hold. Filtered, the count
    is 0, which is zero-exempt. That is the mlb_honest2 ruling (every row reduced
    away as lookahead: nothing valid to protect) applied to rows the ledger has
    flagged as unfit. The forward gate that this precondition protects would
    score none of them either."""
    inc = seed.model("prod", domain="mlb", version=INC_VERSION)
    seed.games(inc, INC_VERSION, date(2026, 7, 1), 2, **HONEST, quarantined=True)
    d = _gate(tmp_path, registry, "mlb", inc)
    assert d.promote is True, d.reason


@pytest.mark.parametrize(
    ("other_version_rows", "promote"),
    [("quarantined", False), ("clean", False), ("none", True)],
)
def test_the_identity_probe_sees_other_version_rows_whatever_their_flag(
    tmp_path, registry, seed, other_version_rows, promote
):
    """DECISION PIN (passes before and after the fix): the zero-vs-mismatch probe is
    NOT quarantine-filtered, from either side. Rows under ANOTHER version prove that
    the model_id has a ledger history the pinned version does not see. That is
    evidence of registry/ledger version drift whether or not those rows are fit to
    score. Filtering OUT quarantined rows would let a stale pinned version whose
    real rows are all quarantined zero-exempt (the ``quarantined`` leg); keeping
    ONLY them would do it for clean rows (the ``clean`` leg). The ``none`` leg shows
    the hold comes from those rows."""
    inc = seed.model("prod", domain="mlb", version=INC_VERSION)
    if other_version_rows != "none":
        seed.games(
            inc, 0, date(2026, 7, 1), 2, **HONEST, quarantined=other_version_rows == "quarantined"
        )
    d = _gate(tmp_path, registry, "mlb", inc)
    assert d.promote is promote, d.reason
    if not promote:
        assert "live-window size UNKNOWN" in d.reason


def test_the_precondition_counts_what_the_gate_scores(seed, db):
    """LOCK: for MLB the precondition's count and the forward gate's game count
    are one quantity (the same WHERE, the same reducer). A predicate added to one
    side only is caught here, and quarantined AND in-play rows are both in the
    mix, so the two drops are independent."""
    from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

    inc = seed.model("prod", domain="mlb", version=INC_VERSION)
    seed.games(inc, INC_VERSION, date(2026, 7, 1), 4, **HONEST, quarantined=False)
    seed.games(inc, INC_VERSION, date(2026, 7, 5), 3, **FLATTERING, quarantined=True)
    seed.games(inc, INC_VERSION, date(2026, 7, 8), 2, **HONEST, quarantined=False, in_play=True)
    _verdict, _events, (_rows, gate_games, _nf, _unp) = m4._run_forward_gate(
        db, "mlb", (inc, INC_VERSION), -0.0096, 0.01, 0.25
    )
    assert _count_incumbent_live_games("mlb", inc, INC_VERSION) == gate_games == 4


@pytest.mark.parametrize(
    ("versions", "expected"),
    [((1, 4), None), ((1,), None), ((4,), None), ((), 0)],
    ids=["other-1-and-4", "other-1-only", "other-4-only", "pinned-only-all-lookahead"],
)
def test_the_identity_probe_scope_is_every_other_version(seed, versions, expected):
    """Pinned version 3. Clean settled rows under ANY other version (below it, above
    it, or both) make the pinned identity's 0 unverifiable: None, fail-closed. The
    last leg is the genuine zero: the pinned version's own rows all reduce away as
    lookahead and no other version exists, so the probe must not see the pinned
    version itself (the mlb_honest2 case)."""
    from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

    pinned = 3
    inc = seed.model("prod", domain="mlb", version=pinned)
    seed.games(inc, pinned, date(2026, 7, 1), 2, **HONEST, quarantined=False, in_play=True)
    for v in versions:
        seed.games(inc, v, date(2026, 7, 10 + v), 1, **HONEST, quarantined=False)
    assert _count_incumbent_live_games("mlb", inc, pinned) == expected
