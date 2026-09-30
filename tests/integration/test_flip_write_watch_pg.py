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


# ── #2427 round 2 ────────────────────────────────────────────────────────────────


def _verdict(sdb: Any, domain: str, subject: str, outcome: str, key: str,
             write_failure: Any = None) -> None:  # fmt: skip
    """One auto_promote row through the archive's REAL writer."""
    from sibyl.research.verdicts import INSERTED, write_verdict

    detail: dict[str, Any] = {"note": "pg2427-r2"}
    if write_failure is not None:
        detail["write_failure"] = write_failure
    result = write_verdict(
        sdb, subject_kind="model", subject_id=subject, domain=domain,
        definition={"challenger_id": subject}, outcome=outcome, stage="auto_promote",
        reason_code=f"{outcome} for {subject}", idempotency_key=key, source="test",
        written_by="test:pg2427", write_trigger="test_flip_write_watch_pg",
        reason_detail=detail,
    )  # fmt: skip
    assert result.status == INSERTED, result


def _wf(kind: str) -> dict[str, Any]:
    return {"kind": kind, "exc_type": "UndefinedTable", "pgcode": "42P01",
            "constraint": None, "errno": None, "message": "boom"}  # fmt: skip


def test_another_domain_s_attempts_are_read_too_on_real_pg(tmp_path: Path) -> None:
    """Item 6: every row here used to be weather, so a suppressive ``AND domain =
    'weather'`` in ATTEMPTS_SQL survived. crypto's two failed rounds page, and a PASS
    resets them, read through the real SELECT."""
    from sibyl.monitoring.flip_write_watch import flip_streaks, read_attempts

    with _schema_ctx(run_072=False) as sdb:
        _verdict(sdb, "crypto", "crypto_x", "INSUFFICIENT",
                 "auto_promote|crypto|crypto_x|1|w|bar:d|run:2026-10-05", _wf("registry_write_failed"))  # fmt: skip
        _verdict(sdb, "crypto", "crypto_x", "INSUFFICIENT",
                 "auto_promote|crypto|crypto_x|1|w|bar:d|run:2026-10-12", _wf("registry_write_failed"))  # fmt: skip
        _verdict(sdb, "weather", THETA, "INSUFFICIENT",
                 "auto_promote|weather|t|1|w|bar:d|run:2026-10-05", _wf("registry_write_failed"))  # fmt: skip
        streaks = flip_streaks(read_attempts(sdb))
        assert (streaks["crypto"].count, streaks["crypto"].pages) == (2, True)
        assert streaks["weather"].count == 1
        _verdict(sdb, "crypto", "crypto_y", "PASS", "auto_promote|crypto|crypto_y|1|p|bar:d")
        streaks = flip_streaks(read_attempts(sdb))
        assert streaks["crypto"].count == 0 and streaks["crypto"].last_success_at is not None


def test_one_round_that_archives_both_kinds_is_one_round_on_real_pg(tmp_path: Path) -> None:
    """Item 5(a) through the REAL ``_record_verdicts``: in ONE weekly run, θ₁'s flip write
    fails and θ₂'s pre-registration fails. Two archive rows, ONE failed round."""
    from sibyl.monitoring.flip_write_watch import flip_streaks, read_attempts
    from sibyl.research.tournament import AutoPromoteDecision, _GateRun

    with _schema_ctx(run_072=False) as sdb:
        t = _tournament(tmp_path)
        t.run_as_of = "2026-10-05T06:42:00+00:00"
        t._gate_run = _GateRun()
        try:
            other = "weather_blend_pg2427b"
            decisions = [
                AutoPromoteDecision(challenger_name=THETA, model_id=THETA, promoted=False,
                                    reason=t._write_failed(THETA, 1, _undefined_table())),
                AutoPromoteDecision(challenger_name=other, model_id=other, promoted=False,
                                    reason=t._preregistration_failed(other, 1, _undefined_table())),
            ]  # fmt: skip
            entries = [SimpleNamespace(challenger_name=n, n_rounds=3) for n in (THETA, other)]
            t._record_verdicts(decisions, entries, _db=sdb)
        finally:
            t._gate_run = None
        streak = flip_streaks(read_attempts(sdb))["weather"]
        assert len(streak.failures) == 2
        assert (streak.count, streak.pages) == (1, False)


def test_malformed_write_failure_evidence_is_counted_on_real_pg(tmp_path: Path) -> None:
    """Item 13, the JSONB SQL for real: a string, a kind-less object and a wrong-case kind
    are counted; a well-formed failure and a PASS are not."""
    from sibyl.monitoring.flip_write_watch import read_malformed

    with _schema_ctx(run_072=False) as sdb:
        _verdict(sdb, "weather", "a", "INSUFFICIENT", "k|a", "registry_write_failed")
        _verdict(sdb, "weather", "b", "INSUFFICIENT", "k|b", {"exc_type": "X"})
        _verdict(sdb, "weather", "c", "INSUFFICIENT", "k|c", _wf("REGISTRY_WRITE_FAILED"))
        _verdict(sdb, "weather", "d", "INSUFFICIENT", "k|d", _wf("registry_write_failed"))
        _verdict(sdb, "weather", "e", "PASS", "k|e")
        _verdict(sdb, "crypto", "f", "INSUFFICIENT", "k|f", ["registry_write_failed"])
        assert read_malformed(sdb) == {"crypto": 1, "weather": 3}
