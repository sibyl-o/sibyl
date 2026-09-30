"""#2427 on REAL PostgreSQL: the tournament's own verdict writer, two weekly runs with no
new scored round in between, the selected θ's flip WRITE failing each time.

On 5e9b0f48f the two runs shared one idempotency key (its only discriminator was the θ's
scored-round count), so the real ``ON CONFLICT (idempotency_key) DO NOTHING`` kept ONE
row and the watch could never count a repeat. Now each such failure is keyed per ROUND.
The watch's own SELECT then reads them (JSONB ``write_failure.kind``, never the display
text in ``reason_code``) and pages at 2; a promotion resets it.

Runs in the throwaway schema of ``test_live_gate_decisions_pg`` (a copy of
``research_verdicts`` with a schema-local sequence; the search path is that schema alone).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .test_live_gate_decisions_pg import _schema_ctx

pytestmark = pytest.mark.integration

THETA = "weather_blend_pg2427"


def _tournament(tmp_path: Path) -> Any:
    from sibyl.research.tournament import WeatherTournament

    t = WeatherTournament(state_path=tmp_path / "state.json")
    t._current_regime = lambda: None  # type: ignore[method-assign]
    return t


def _archive(t: Any, sdb: Any, run_as_of: str, *, promoted: bool = False) -> None:
    """One weekly run's decision for THETA through the REAL ``_record_verdicts``."""
    from sibyl.research.tournament import (
        AutoPromoteDecision,
        Reason,
        ReasonCode,
        _GateRun,
    )

    t.run_as_of = run_as_of
    t._gate_run = _GateRun()
    try:
        if promoted:
            reason = Reason(ReasonCode.PAIRED_GATE_PASS, "paired gate PASS")
        else:  # the flip's own failure path: the Reason AND this run's evidence
            reason = t._write_failed(THETA, 1, _undefined_table())
        entry = SimpleNamespace(challenger_name=THETA, n_rounds=3)  # NO new scored round
        decision = AutoPromoteDecision(challenger_name=THETA, model_id=THETA,
                                       promoted=promoted, reason=reason)  # fmt: skip
        t._record_verdicts([decision], [entry], _db=sdb)
    finally:
        t._gate_run = None


def _undefined_table() -> Exception:
    class UndefinedTable(Exception):
        pgcode = "42P01"
        diag = SimpleNamespace(constraint_name=None)

    return UndefinedTable('relation "model_registry_transitions" does not exist')


def _rows(sdb: Any) -> list[dict[str, Any]]:
    return sdb.fetch_all_dicts(
        "SELECT idempotency_key, outcome, reason_code, reason_detail->'write_failure' AS wf "
        "FROM research_verdicts WHERE subject_id = %s ORDER BY verdict_id",
        (THETA,),
    )


def test_two_rounds_of_the_same_failure_are_two_rows_and_the_watch_pages_on_real_pg(
    tmp_path: Path,
) -> None:
    from sibyl.monitoring.flip_write_watch import flip_streaks, read_attempts

    with _schema_ctx(run_072=False) as sdb:
        t = _tournament(tmp_path)
        _archive(t, sdb, "2026-10-05T06:42:00+00:00")
        _archive(t, sdb, "2026-10-05T06:42:00+00:00")  # a re-run of the SAME round
        _archive(t, sdb, "2026-10-12T06:42:00+00:00")  # the next round, no new score
        rows = _rows(sdb)
        assert len(rows) == 2, rows  # the re-run collapsed, the next round did not
        assert [r["idempotency_key"].rsplit("|run:", 1)[1] for r in rows] == [
            "2026-10-05T06:42:00+00:00",
            "2026-10-12T06:42:00+00:00",
        ]
        assert all(r["wf"]["kind"] == "registry_write_failed" for r in rows)
        assert all("registry_write_failed" not in r["reason_code"] for r in rows)  # TEXT

        streak = flip_streaks(read_attempts(sdb))["weather"]
        assert (streak.count, streak.pages) == (2, True)
        assert [f.evidence["pgcode"] for f in streak.failures] == ["42P01", "42P01"]

        _archive(t, sdb, "2026-10-19T06:42:00+00:00", promoted=True)
        streak = flip_streaks(read_attempts(sdb))["weather"]
        assert (streak.count, streak.pages) == (0, False)
        promotion = _rows(sdb)[-1]
        assert promotion["outcome"] == "PASS" and promotion["wf"] is None
        assert "|run:" not in promotion["idempotency_key"]
