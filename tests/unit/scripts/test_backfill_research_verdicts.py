"""tests/unit/scripts/test_backfill_research_verdicts.py — the prose corpus.

The most consequential negative results in the system's history live in
markdown. These tests pin the properties that make importing them safe: nothing
writes without --apply, hand-entered rows are always distinguishable from
live-captured ones, and the MLB verdict records BOTH legs rather than
flattening a partial pass into "FAIL".
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backfill_research_verdicts.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("backfill_research_verdicts", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["backfill_research_verdicts"] = mod
    spec.loader.exec_module(mod)
    return mod


b = _load_module()


def _capture():
    written: list[dict] = []

    def _record(_db, **kw):
        written.append(kw)
        return len(written)

    return written, _record


def test_dry_run_writes_nothing():
    written, rec = _capture()
    results = b.backfill(object(), apply=False, _record=rec)
    assert written == []
    assert all(r["written"] is None for r in results)


def test_apply_writes_every_entry():
    written, rec = _capture()
    b.backfill(object(), apply=True, _record=rec)
    assert len(written) == len(b.CORPUS)


def test_every_row_is_marked_as_a_manual_backfill():
    """A hand-entered row must never masquerade as live-captured."""
    written, rec = _capture()
    b.backfill(object(), apply=True, _record=rec)
    assert all(w["source"] == "backfill:manual" for w in written)
    assert all(w["written_by"] == "operator:backfill" for w in written)


def test_no_regime_is_fabricated():
    """These were read from documents; the conditions were never recorded."""
    written, rec = _capture()
    b.backfill(object(), apply=True, _record=rec)
    assert all(w["regime"] is None for w in written)


def test_mlb_records_both_legs_not_just_the_failure():
    """The excess bar was MET; only the Brier ceiling failed.

    Recording a bare FAIL would misrepresent a partial pass as a total loss and
    could wrongly retire the whole approach.
    """
    written, rec = _capture()
    b.backfill(object(), apply=True, _record=rec)
    mlb = next(w for w in written if w["subject_id"] == "mlb_20260712")
    d = mlb["reason_detail"]
    assert mlb["outcome"] == "FAIL"
    assert d["excess_leg"] == "MET"
    assert d["brier_leg"] == "FAILED"
    assert d["excess_vs_market"] == 0.0139
    assert d["brier"] == 0.2592


def test_invalidated_results_are_INSUFFICIENT_not_FAIL():
    """A number on a retired basis cannot support 'it failed' either.

    ADR-028 invalidated the v8 lever measurements; calling them FAIL would be
    the same over-claim in the opposite direction.
    """
    written, rec = _capture()
    b.backfill(object(), apply=True, _record=rec)
    v8 = next(w for w in written if w["subject_id"] == "equities_v8_levers")
    assert v8["outcome"] == "INSUFFICIENT"


def test_every_entry_cites_its_source_document():
    """A later reader must be able to audit the judgement, not just trust it."""
    written, rec = _capture()
    b.backfill(object(), apply=True, _record=rec)
    assert all(w["reason_detail"].get("source_doc") for w in written)


def test_idempotency_keys_are_stable_and_distinct():
    keys = [b._idempotency_key(e) for e in b.CORPUS]
    assert len(set(keys)) == len(keys)
    assert keys == [b._idempotency_key(e) for e in b.CORPUS]


def test_one_bad_row_does_not_stop_the_rest():
    calls = {"n": 0}

    def flaky(_db, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return calls["n"]

    results = b.backfill(object(), apply=True, _record=flaky)
    assert len(results) == len(b.CORPUS)
    assert any("error" in r for r in results)
    assert any(r.get("written") for r in results)


def test_cli_defaults_to_dry_run(capsys):
    rc = b.main([])
    assert rc == 0
    assert "DRY RUN" in capsys.readouterr().err


def test_shadow_void_entry_is_insufficient_and_names_the_exact_model():
    """VS-10: the lost 2026-05-31 shadow is archived as UNSCOREABLE, not as a FAIL.

    INSUFFICIENT is the honest outcome (no VOID exists; FAIL would over-claim a result
    that was never shown wrong on its own terms), and the definition must name the
    model_id so its fingerprint cannot collide with the feature-level v8-levers row.
    """
    rows = [e for e in b.CORPUS if e["subject_id"] == "equities_v8_use_meta_features_2026-05-31"]
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "INSUFFICIENT"
    assert row["stage"] == "revocation"
    assert row["reason_code"] == "artifact_missing_unscoreable"
    assert row["subject_version"] == 8
    assert row["definition"]["model_id"] == row["subject_id"]
    assert row["definition"]["use_meta_features"] is True
    assert row["bar"]["basis"] == "shared_calendar_cross_section"
    assert row["bar"]["rank_ic_min"] == 0.0563
    assert row["n_observations"] == 0
    levers = [e for e in b.CORPUS if e["subject_id"] == "equities_v8_levers"]
    assert levers and levers[0]["definition"] != row["definition"]
    assert b._idempotency_key(row) == (
        "backfill:manual|equities|equities_v8_use_meta_features_2026-05-31|artifact_missing_unscoreable"
    )
