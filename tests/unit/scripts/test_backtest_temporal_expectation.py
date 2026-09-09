"""The replay harness's own logic — the gate that judged the layer.

`replay()` is pure given fake providers, so the rules that make the harness a
gate rather than a report are pinned here without Postgres:

* a FALSE_QUIET (verdict QUIET on a day WITH rows) not in KNOWN_RESIDUALS is a
  NEW finding and sets the flag — the STOP condition stays strict for anything
  the layer has not already been shown to miss;
* a KNOWN residual is counted and listed but never sets the flag, and every
  entry must carry a reason and an expiry, so "we knew about that" cannot be
  added silently;
* a residual is a PREDICATE: not reproduced, expired (`until` inclusive), or
  its domain absent from the replay ⇒ STALE and the gate fires;
* an INSTRUMENT FAILURE is `Verdict.broken`, driven here through the REAL
  providers — round 1 of panel review found the substring markers missed
  `venue_session`'s exception path, and the tests injected hand-written
  strings, so a dead NYSE calendar exited 0;
* FALSE_DEAD (ACTIVE with no rows) never gates — it is the noisy direction;
* a retired unit's post-retirement days are EXCLUDED, not counted dead;
* a domain with no ACTIVE verdict in the window is marked UNFALSIFIABLE, and a
  domain whose EVERY day is UNKNOWN is marked UNVALIDATED — reported on its own
  line, never gating, never silent;
* `main()` is driven end-to-end with `--activity`, because the exit code is
  the only thing the harness exists for (Kimi, round 1: `return 2 → return 0`
  survived a suite that never called it).
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum
from pathlib import Path

from sibyl.temporal import Expectation
from sibyl.temporal.event_coverage import EventCoverageProvider, ScheduleWindow
from sibyl.temporal.print_schedule import PrintScheduleProvider
from sibyl.temporal.registry import DOMAIN_CLOCKS, expectation
from sibyl.temporal.venue_session import VenueSessionProvider

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backtest_temporal_expectation.py"
_spec = importlib.util.spec_from_file_location("backtest_temporal_expectation", _SCRIPT)
assert _spec and _spec.loader
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)


class E(Enum):
    ACTIVE = "active"
    QUIET = "quiet"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class _V:
    state: E
    reason: str = "fake"
    broken: bool = False


def _verdicts(mapping: dict[date, E | _V]):
    """An expectation_fn that answers from a fixed per-day table.

    Values may be a bare state (wrapped with a placeholder reason) or a full
    ``_V`` when the REASON or the ``broken`` flag is the thing under test."""

    def expectation_fn(domain: str, as_of: date, *, providers):
        v = mapping.get(as_of, E.ACTIVE)
        return v if isinstance(v, _V) else _V(v)

    return expectation_fn


CLOCKS = {
    "nfl": ("venue_session", "event_coverage"),
    "crypto": ("venue_session", "event_coverage"),
    "equities": ("venue_session", "event_coverage"),
}
D1, D2, D3 = date(2026, 8, 1), date(2026, 8, 2), date(2026, 8, 3)


RUN_DAY = date(2026, 9, 8)  # inside every residual's `until`; tests override to expire

NFL_RESIDUAL_DAYS = sorted(d for (dom, d) in harness.KNOWN_RESIDUALS if dom == "nfl")
LATEST_UNTIL = max(u for (_r, u) in harness.KNOWN_RESIDUALS.values())


def _all_residuals_reproduced() -> tuple[dict, dict]:
    """A fixture in which every NFL residual is observed as (QUIET, rows>0)."""
    activity = {"nfl": {d: 3 for d in NFL_RESIDUAL_DAYS}}
    mapping = {d: E.QUIET for d in NFL_RESIDUAL_DAYS}
    return activity, mapping


def _run(activity, mapping, *, today=RUN_DAY, with_residuals=True):
    """Replay with fake verdicts. By default the NFL residuals are included and
    reproduced, so a fixture about some OTHER domain does not trip the
    absent-domain STALE rule it is not testing."""
    if with_residuals and "nfl" not in activity:
        res_activity, res_mapping = _all_residuals_reproduced()
        activity = {**activity, **res_activity}
        mapping = {**mapping, **res_mapping}
    return harness.replay(
        activity,
        providers=[],
        expectation_fn=_verdicts(mapping),
        domain_clocks=CLOCKS,
        expectation_enum=E,
        today=today,
    )


def _run_real(activity, providers, *, today=RUN_DAY):
    """Replay through the REAL registry and compose, with the given providers."""
    return harness.replay(
        activity,
        providers=providers,
        expectation_fn=expectation,
        domain_clocks=DOMAIN_CLOCKS,
        expectation_enum=Expectation,
        today=today,
    )


def _quiet_forever(domain: str, as_of: date) -> ScheduleWindow:
    """A schedule fetch with no event in any lookahead and a far horizon:
    every SCHEDULED day reads QUIET with coverage."""
    return ScheduleWindow(frozenset(), date(2027, 4, 11), "fake")


def _real_stack(fetch=_quiet_forever) -> list:
    return [VenueSessionProvider(), EventCoverageProvider(fetch=fetch), PrintScheduleProvider()]


class TestTheStopCondition:
    def test_a_new_false_quiet_sets_the_flag(self):
        # crypto has no residuals, so the fixture isolates the NEW case
        summary, _, flag = _run({"crypto": {D1: 5}}, {D1: E.QUIET})
        assert flag is True
        assert summary["crypto"]["FALSE_QUIET"] == 1
        assert summary["crypto"]["false_quiet_days"] == [D1.isoformat()]

    def test_a_single_row_is_activity(self):
        """`n > 0`, not `n > 1`: one row hidden is one row hidden (Grok, GLM —
        every earlier fixture used 3-5 rows)."""
        summary, _, flag = _run({"crypto": {D1: 1}}, {D1: E.QUIET})
        assert flag is True and summary["crypto"]["FALSE_QUIET"] == 1

    def test_known_residuals_that_all_reproduce_do_not_set_the_flag(self):
        """The first version of this test reproduced ONE of NFL's three residual
        days; the re-validation predicate correctly read the other two as STALE
        and fired. The gate was right and the test was wrong."""
        activity, mapping = _all_residuals_reproduced()
        summary, _, flag = _run(activity, mapping)
        assert flag is False, summary["nfl"]
        assert summary["nfl"]["FALSE_QUIET"] == 0
        assert summary["nfl"]["KNOWN_RESIDUAL"] == len(NFL_RESIDUAL_DAYS)
        assert summary["nfl"]["STALE_RESIDUAL"] == 0
        assert summary["nfl"]["known_residual_days"] == [d.isoformat() for d in NFL_RESIDUAL_DAYS]

    def test_a_known_residual_does_not_excuse_a_NEW_one_beside_it(self):
        activity, mapping = _all_residuals_reproduced()
        activity["nfl"][D3] = 4
        mapping[D3] = E.QUIET
        summary, _, flag = _run(activity, mapping)
        assert flag is True
        assert summary["nfl"]["FALSE_QUIET"] == 1
        assert summary["nfl"]["KNOWN_RESIDUAL"] == len(NFL_RESIDUAL_DAYS)

    def test_false_dead_never_gates(self):
        summary, _, flag = _run({"crypto": {D1: 0, D2: 7}}, {D1: E.ACTIVE, D2: E.ACTIVE})
        assert flag is False
        assert summary["crypto"]["FALSE_DEAD"] == 1

    def test_every_known_residual_carries_a_reason_and_an_expiry(self):
        """An entry is a predicate with a deadline, not a comment."""
        for key, (reason, until) in harness.KNOWN_RESIDUALS.items():
            assert isinstance(reason, str) and reason.strip(), key
            assert isinstance(until, date), key


class TestAResidualIsAPredicate:
    """Panel review (PR #2145): a reason string cannot fail, so a contributor
    could bless a real defect with a plausible sentence and green the gate. An
    entry now has to REPRODUCE every replay — rows present, verdict still QUIET —
    it expires, and its domain has to be REACHED. The moment the rows or the
    verdict move, or the domain vanishes from the replay, it fires."""

    def test_a_residual_whose_rows_are_gone_is_STALE_and_gates(self):
        activity, mapping = _all_residuals_reproduced()
        gone = NFL_RESIDUAL_DAYS[0]
        activity["nfl"][gone] = 0  # a backfill removed the rows
        summary, _, flag = _run(activity, mapping)
        assert flag is True
        assert summary["nfl"]["STALE_RESIDUAL"] == 1
        assert "not reproduced" in summary["nfl"]["stale_residuals"][0]
        assert gone.isoformat() in summary["nfl"]["stale_residuals"][0]

    def test_a_residual_whose_verdict_changed_is_STALE_and_gates(self):
        activity, mapping = _all_residuals_reproduced()
        fixed = NFL_RESIDUAL_DAYS[1]
        mapping[fixed] = E.ACTIVE  # a fetcher fix now sees the slate
        summary, _, flag = _run(activity, mapping)
        assert flag is True
        assert summary["nfl"]["STALE_RESIDUAL"] == 1
        assert summary["nfl"]["FALSE_QUIET"] == 0, "it did not become a new false-quiet"

    def test_an_expired_residual_gates_even_if_it_still_reproduces(self):
        activity, mapping = _all_residuals_reproduced()
        summary, _, flag = _run(
            activity, mapping, today=date.fromordinal(LATEST_UNTIL.toordinal() + 1)
        )
        assert flag is True
        assert summary["nfl"]["STALE_RESIDUAL"] == len(NFL_RESIDUAL_DAYS)
        assert all("expired" in s for s in summary["nfl"]["stale_residuals"])

    def test_until_is_inclusive_the_entry_is_valid_on_its_last_day(self):
        """`run_day == until` is NOT expired: the entry is valid through `until`
        and stale from the day after. Mistral's `>=` would expire a waiver on
        its own last valid day; nothing pinned the boundary either way."""
        activity, mapping = _all_residuals_reproduced()
        summary, _, flag = _run(activity, mapping, today=LATEST_UNTIL)
        assert flag is False, summary["nfl"]["stale_residuals"]
        assert summary["nfl"]["STALE_RESIDUAL"] == 0

    def test_an_expired_and_unreproduced_residual_names_both(self):
        """Gemini (round 1): `if/elif` shadowed "not reproduced" behind
        "expired", so the operator lost the fact that the defect no longer
        reproduces either. One STALE entry, both reasons."""
        activity, mapping = _all_residuals_reproduced()
        activity["nfl"][NFL_RESIDUAL_DAYS[0]] = 0
        summary, _, flag = _run(
            activity, mapping, today=date.fromordinal(LATEST_UNTIL.toordinal() + 1)
        )
        assert flag is True
        first = next(
            s for s in summary["nfl"]["stale_residuals"] if NFL_RESIDUAL_DAYS[0].isoformat() in s
        )
        assert "expired" in first and "not reproduced" in first, first
        assert summary["nfl"]["STALE_RESIDUAL"] == len(NFL_RESIDUAL_DAYS), "not double-counted"

    def test_a_residual_for_a_domain_absent_from_the_replay_is_STALE_and_gates(self):
        """Five legs (round 1): a crypto-only CSV never reached NFL, so an
        expired or dead NFL waiver greened the gate — and the previous version
        of this test locked that in as intended. A waiver that cannot be
        re-validated is a finding."""
        summary, _, flag = _run({"crypto": {D1: 5}}, {D1: E.ACTIVE}, with_residuals=False)
        assert flag is True
        assert summary["nfl"]["STALE_RESIDUAL"] == len(NFL_RESIDUAL_DAYS)
        assert summary["nfl"]["validated"] is False
        assert "absent" in summary["nfl"]["note"]
        assert all("cannot re-validate" in s for s in summary["nfl"]["stale_residuals"])

    def test_a_residual_for_an_unmapped_domain_is_STALE_too(self):
        clocks = {"crypto": ("venue_session", "event_coverage")}  # nfl not mapped
        activity, mapping = _all_residuals_reproduced()
        activity["crypto"] = {D1: 5}
        mapping[D1] = E.ACTIVE
        summary, _, flag = harness.replay(
            activity,
            providers=[],
            expectation_fn=_verdicts(mapping),
            domain_clocks=clocks,
            expectation_enum=E,
            today=RUN_DAY,
        )
        assert flag is True
        assert summary["nfl"]["STALE_RESIDUAL"] == len(NFL_RESIDUAL_DAYS)
        assert "not mapped" in summary["nfl"]["note"]

    def test_the_run_day_basis_is_UTC_named_not_the_hosts_clock(self, monkeypatch):
        """22:00 ET on the last valid day is already the next UTC date. The
        residual keys are ET days; judging expiry on UTC can only expire an
        entry EARLY — toward the gate firing — never late. Pinned so the basis
        is a named choice, not `date.today()`'s host zone (OpenAI, Grok)."""
        seen: list = []

        class _FrozenNow:
            @staticmethod
            def now(tz=None):
                seen.append(tz)
                # 2027-01-01 03:00 UTC == 2026-12-31 22:00 ET
                return datetime(LATEST_UNTIL.year + 1, 1, 1, 3, 0, tzinfo=UTC)

        monkeypatch.setattr(harness, "datetime", _FrozenNow)
        activity, mapping = _all_residuals_reproduced()
        summary, _, flag = _run(activity, mapping, today=None)
        assert seen == [UTC], "the run day must be taken in a NAMED zone"
        assert flag is True and summary["nfl"]["STALE_RESIDUAL"] == len(NFL_RESIDUAL_DAYS), (
            "on the UTC basis the entries expired; on ET they would still be valid"
        )


class TestAnInstrumentFailureCannotGreenTheGate:
    """Panel review (DeepSeek): a provider that dies mid-span turns every later
    day UNKNOWN, and a FALSE_QUIET-only gate exits 0 having validated nothing
    for that tail. Round 1 (six legs): the substring markers that answered that
    missed `venue_session`'s `"NYSE calendar raised …"`, and the tests here
    injected the marker strings by hand. Now the gate is `Verdict.broken`, and
    these tests drive the REAL providers through the REAL registry."""

    def test_a_dead_nyse_calendar_gates(self):
        """The round-1 evader, end-to-end: equities on a calendar that raises.
        The reason contains neither of the old markers."""

        def broken(d: date) -> bool:
            raise RuntimeError("holiday table unreadable")

        providers = [
            VenueSessionProvider(is_trading_day=broken),
            EventCoverageProvider(fetch=_quiet_forever),
        ]
        activity = {"equities": {D1: 0, D2: 0}, **_all_residuals_reproduced()[0]}
        summary, table, flag = _run_real(activity, providers)
        assert flag is True
        assert summary["equities"]["INSTRUMENT_FAILURE"] == 2
        reasons = [r["reason"] for r in table if r["domain"] == "equities"]
        assert all("NYSE calendar raised RuntimeError" in r for r in reasons)
        assert all("provider raised " not in r and " unavailable: " not in r for r in reasons), (
            "this reason evaded the substring markers; the flag must not depend on text"
        )

    def test_a_calendar_that_never_opens_gates(self):
        providers = [
            VenueSessionProvider(is_trading_day=lambda d: False),
            EventCoverageProvider(fetch=_quiet_forever),
        ]
        activity = {"equities": {D1: 0}, **_all_residuals_reproduced()[0]}
        summary, _, flag = _run_real(activity, providers)
        assert flag is True and summary["equities"]["INSTRUMENT_FAILURE"] == 1

    def test_a_raising_schedule_fetch_gates(self):
        def boom(domain: str, as_of: date) -> ScheduleWindow:
            raise ConnectionError("pg down")

        activity = {"nhl": {D1: 0, D2: 0}, **_all_residuals_reproduced()[0]}

        # nfl residuals need a WORKING fetch to reproduce; nhl gets the dead one
        def fetch(domain: str, as_of: date) -> ScheduleWindow:
            return boom(domain, as_of) if domain == "nhl" else _quiet_forever(domain, as_of)

        summary, _, flag = _run_real(activity, _real_stack(fetch))
        assert flag is True
        assert summary["nhl"]["INSTRUMENT_FAILURE"] == 2

    def test_a_missing_required_provider_gates(self):
        """No print_schedule provider for weather: the registry manufactures
        a broken UNKNOWN. The harness's `main()` refuses a missing
        event_coverage up front; this is the defence when any other clock is
        missing (Kimi M2, round 1)."""
        providers = [VenueSessionProvider(), EventCoverageProvider(fetch=_quiet_forever)]
        activity = {"weather": {D1: 4}, **_all_residuals_reproduced()[0]}
        summary, _, flag = _run_real(activity, providers)
        assert flag is True and summary["weather"]["INSTRUMENT_FAILURE"] == 1

    def test_a_raised_provider_gates_through_the_registry(self):
        class _Raises:
            clock = "venue_session"

            def read(self, domain: str, as_of: date):
                raise OSError("boom")

        activity = {"crypto": {D1: 0}, **_all_residuals_reproduced()[0]}
        providers = [
            _Raises(),
            EventCoverageProvider(fetch=_quiet_forever),
            PrintScheduleProvider(),
        ]
        summary, _, flag = _run_real(activity, providers)
        assert flag is True and summary["crypto"]["INSTRUMENT_FAILURE"] == 1

    def test_a_declared_unknown_does_not_gate(self):
        """NO_SOURCE_YET (equities) and a forward window exhausted (nhl), both
        through the real providers: UNKNOWN, counted, visible, not broken."""
        exhausted = ScheduleWindow(frozenset(), date(2026, 8, 3), "nhl_games")
        providers = _real_stack(
            lambda domain, as_of: exhausted if domain == "nhl" else _quiet_forever(domain, as_of)
        )
        activity = {"equities": {D1: 0}, "nhl": {D1: 0}, **_all_residuals_reproduced()[0]}
        summary, table, flag = _run_real(activity, providers)
        assert flag is False, [r for r in table if r["verdict"] == "unknown"]
        assert summary["equities"]["INSTRUMENT_FAILURE"] == 0
        assert summary["nhl"]["INSTRUMENT_FAILURE"] == 0
        assert summary["equities"]["unknown"] == 1 and summary["nhl"]["unknown"] == 1

    def test_the_flag_is_the_gate_not_the_reason_text(self):
        """A verdict flagged broken with a bland reason gates; an unflagged one
        whose reason SAYS 'provider raised' does not. The text is for people."""
        mapping = {D1: _V(E.UNKNOWN, "nothing to see here", broken=True)}
        summary, _, flag = _run({"crypto": {D1: 0}}, mapping)
        assert flag is True and summary["crypto"]["INSTRUMENT_FAILURE"] == 1
        mapping = {D1: _V(E.UNKNOWN, "event_coverage=unknown: provider raised X", broken=False)}
        summary, _, flag = _run({"crypto": {D1: 0}}, mapping)
        assert flag is False and summary["crypto"]["INSTRUMENT_FAILURE"] == 0


class TestUnvalidatedIsNeverSilent:
    """OpenAI, Kimi (round 1): the PR body's "equities 29/29 UNKNOWN, economics
    71/71 UNKNOWN" were tautologies guaranteed before any data was read — a
    declared domain can produce neither disagreement class, so its clean line
    validated nothing. A 100 %-UNKNOWN domain is now UNVALIDATED: its own
    summary state, printed on every run, non-gating."""

    def test_a_domain_that_is_all_unknown_is_UNVALIDATED_not_clean(self):
        summary, _, flag = _run({"equities": {D1: 0, D2: 300}}, {D1: E.UNKNOWN, D2: E.UNKNOWN})
        assert flag is False, "non-gating"
        assert summary["equities"]["validated"] is False
        assert "UNVALIDATED" in summary["equities"]["active_branch"]

    def test_a_domain_with_any_answered_day_is_validated(self):
        summary, _, _ = _run(
            {"nfl": {D1: 0, D2: 0}}, {D1: E.UNKNOWN, D2: E.QUIET}, with_residuals=True
        )
        assert summary["nfl"]["validated"] is True
        # no ACTIVE day, so still unfalsifiable — a weaker, distinct statement
        assert "UNFALSIFIABLE" in summary["nfl"]["active_branch"]

    def test_the_real_declared_domains_are_UNVALIDATED_end_to_end(self):
        activity = {
            "equities": {D1: 0, D2: 0},
            "economics": {D1: 3},
            **_all_residuals_reproduced()[0],
        }
        summary, _, flag = _run_real(activity, _real_stack())
        assert flag is False
        assert summary["equities"]["validated"] is False
        assert summary["economics"]["validated"] is False
        assert summary["nfl"]["validated"] is True


class TestTheTruthHasABasis:
    """The CSV cannot say which civil day it was grouped on, so the query that
    makes it lives in the harness and is pinned here. The first two replays
    used ``predicted_at::date`` (UTC): Festina's rows are written Monday
    23:00 ET, Tuesday UTC, so every equities run was judged on the wrong day
    and 17 (domain, day) cells flipped between zero and non-zero on regroup."""

    def test_truth_is_grouped_on_the_ET_civil_day(self):
        sql = harness.TRUTH_SQL
        assert "AT TIME ZONE 'America/New_York'" in sql, sql
        assert "predicted_at" in sql and "is_backtest" in sql
        assert "predicted_at::date" not in sql, "UTC ::date is the replay-1/2 defect"

    def test_print_truth_sql_is_a_clean_exit(self, capsys):
        rc = harness.main(["--print-truth-sql"])
        assert rc == 0
        assert "America/New_York" in capsys.readouterr().out

    def test_activity_is_required_without_the_flag(self, capsys):
        assert harness.main([]) == 1
        assert "print-truth-sql" in capsys.readouterr().err


def _write_activity(tmp_path: Path, rows: dict[str, dict[date, int]]) -> Path:
    p = tmp_path / "activity.csv"
    lines = ["domain,d,count"]
    for dom, days in rows.items():
        for d, n in sorted(days.items()):
            lines.append(f"{dom},{d.isoformat()},{n}")
    p.write_text("\n".join(lines) + "\n")
    return p


class TestMainEndToEnd:
    """`main(["--activity", …])`, the way the operator runs it on gmk, with the
    provider build patched at its seam. The exit code is the contract."""

    def test_clean_replay_exits_0_and_names_unvalidated_domains(
        self, tmp_path, capsys, monkeypatch
    ):
        monkeypatch.setattr("sibyl.temporal.wiring.default_providers", lambda: _real_stack())
        csv_path = _write_activity(
            tmp_path, {"equities": {D1: 0, D2: 300}, **_all_residuals_reproduced()[0]}
        )
        rc = harness.main(["--activity", str(csv_path)])
        out = capsys.readouterr()
        assert rc == 0, out.err
        assert "clean:" in out.out and "3 known residual(s)" in out.out
        assert "UNVALIDATED: equities" in out.err, (
            "must be named on every run, not only when detected"
        )
        assert "1 domain(s) UNVALIDATED" in out.out

    def test_a_new_false_quiet_exits_2(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr("sibyl.temporal.wiring.default_providers", lambda: _real_stack())
        csv_path = _write_activity(tmp_path, {"nhl": {D1: 5}, **_all_residuals_reproduced()[0]})
        rc = harness.main(["--activity", str(csv_path)])
        out = capsys.readouterr()
        assert rc == 2, out.out
        assert "DETECTED: new FALSE_QUIET=1" in out.err

    def test_a_dead_calendar_exits_2(self, tmp_path, capsys, monkeypatch):
        def broken(d: date) -> bool:
            raise RuntimeError("holiday table unreadable")

        monkeypatch.setattr(
            "sibyl.temporal.wiring.default_providers",
            lambda: [
                VenueSessionProvider(is_trading_day=broken),
                EventCoverageProvider(fetch=_quiet_forever),
                PrintScheduleProvider(),
            ],
        )
        csv_path = _write_activity(
            tmp_path, {"equities": {D1: 0}, **_all_residuals_reproduced()[0]}
        )
        rc = harness.main(["--activity", str(csv_path)])
        assert rc == 2
        assert "instrument failure=1" in capsys.readouterr().err

    def test_an_absent_residual_domain_exits_2(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr("sibyl.temporal.wiring.default_providers", lambda: _real_stack())
        csv_path = _write_activity(tmp_path, {"crypto": {D1: 5}})
        rc = harness.main(["--activity", str(csv_path)])
        out = capsys.readouterr()
        assert rc == 2, out.out
        assert "stale residual=3" in out.err

    def test_no_event_coverage_provider_is_BROKEN_exit_1(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(
            "sibyl.temporal.wiring.default_providers",
            lambda: [VenueSessionProvider(), PrintScheduleProvider()],
        )
        csv_path = _write_activity(tmp_path, _all_residuals_reproduced()[0])
        rc = harness.main(["--activity", str(csv_path)])
        assert rc == 1
        assert "BROKEN: no event_coverage provider" in capsys.readouterr().err

    def test_a_missing_csv_is_BROKEN_exit_1(self, tmp_path, capsys):
        assert harness.main(["--activity", str(tmp_path / "nope.csv")]) == 1
        assert "not found" in capsys.readouterr().err


class TestProcessFactsAndFalsifiability:
    def test_a_retired_units_later_days_are_excluded_not_dead(self):
        retired = harness._RETIRED["crypto"]
        after = date.fromordinal(retired.toordinal() + 1)
        summary, table, flag = _run(
            {"crypto": {retired: 100, after: 0}}, {retired: E.ACTIVE, after: E.ACTIVE}
        )
        assert flag is False
        assert summary["crypto"]["FALSE_DEAD"] == 0
        assert summary["crypto"]["excluded_retired"] == 1
        assert all(r["day"] != after.isoformat() for r in table)

    def test_a_domain_with_no_active_day_is_marked_unfalsifiable(self):
        summary, _, _ = _run({"nfl": {D1: 0}}, {D1: E.QUIET}, with_residuals=False)
        assert "UNFALSIFIABLE" in summary["nfl"]["active_branch"]

    def test_a_domain_with_an_active_day_is_exercised(self):
        summary, _, _ = _run({"nfl": {D1: 2}}, {D1: E.ACTIVE}, with_residuals=False)
        assert summary["nfl"]["active_branch"] == "exercised"

    def test_an_unmapped_domain_is_skipped_with_a_note(self):
        summary, _, flag = _run({"bonds": {D1: 9}}, {D1: E.QUIET})
        assert flag is False
        assert "skipped" in summary["bonds"]["note"]
