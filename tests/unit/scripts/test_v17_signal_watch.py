"""The v17 signal watch's readiness verdict.

READY must fire exactly when a medium-bucket cell becomes measurable under the
latency-honest split (neither insufficient nor degenerate) — the data-gate from
the #1314-#1318 arc lifting.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location("watch", Path("scripts/v17_signal_watch.py"))
watch = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(watch)

_DIAG = {"verdict": "RECALIBRATABLE_SIGNAL", "n_members": 5}


def test_accumulating_while_medium_cells_starved():
    per_hz = {
        "crypto_itransformer_v17": {
            "medium(3-8d)": {"insufficient": True, "n_train": 0, "n_eval": 17742},
            "short(≤2d)": {"insufficient": False, "n_eval": 8825, "brier_skill_after": -0.04},
        },
        "crypto_mamba_v17": {
            "medium(3-8d)": {"degenerate": True, "n_train": 500, "n_eval": 100},
        },
    }
    r = watch.readiness(per_hz, _DIAG)
    assert r["status"] == "ACCUMULATING"
    assert r["medium_measurable"] == []
    assert r["verdict"] == "RECALIBRATABLE_SIGNAL"


def test_ready_when_a_medium_cell_becomes_measurable():
    per_hz = {
        "crypto_itransformer_v17": {
            "medium(3-8d)": {
                "insufficient": False,
                "n_eval": 5000,
                "brier_skill_after": 0.011,
            },
        },
        "crypto_kan_v17": {
            "medium(3-8d)": {
                "insufficient": False,
                "n_eval": 4000,
                "brier_skill_after": -0.2,
            },
        },
    }
    r = watch.readiness(per_hz, _DIAG)
    assert r["status"] == "READY"
    # best (highest brier_skill_after) first
    assert r["medium_measurable"][0]["member"] == "crypto_itransformer_v17"
    assert len(r["medium_measurable"]) == 2


def test_short_and_long_cells_never_trigger_ready():
    per_hz = {
        "crypto_tft_v17": {
            "short(≤2d)": {"insufficient": False, "n_eval": 9000, "brier_skill_after": 0.5},
            "long(≥9d)": {"insufficient": False, "n_eval": 4000, "brier_skill_after": 0.5},
        }
    }
    r = watch.readiness(per_hz, _DIAG)
    assert r["status"] == "ACCUMULATING"


def test_tiny_measurable_cell_does_not_lift_the_gate():
    # measurable but below MIN_EVAL_FOR_READY: surfaced, yet still ACCUMULATING
    per_hz = {
        "crypto_itransformer_v17": {
            "medium(3-8d)": {"insufficient": False, "n_eval": 60, "brier_skill_after": 0.9},
        }
    }
    r = watch.readiness(per_hz, _DIAG)
    assert r["status"] == "ACCUMULATING"
    assert len(r["medium_measurable"]) == 1  # visible, just not gate-lifting


def test_filter_window_streams_trailing_days(tmp_path):
    from datetime import UTC, datetime

    now = datetime(2026, 9, 1, tzinfo=UTC)
    src = tmp_path / "src.jsonl"
    rows = [
        {"decided_at": "2026-08-30T00:00:00+00:00", "x": "recent"},
        {"decided_at": "2026-05-01T00:00:00+00:00", "x": "old"},
        {"x": "no_decided_at_kept_defensively"},
    ]
    src.write_text("\n".join(json.dumps(r) for r in rows))
    dst = tmp_path / "dst.jsonl"
    n = watch.filter_window(src, dst, window_days=90, now=now)
    kept = [json.loads(line)["x"] for line in dst.read_text().splitlines()]
    assert n == 2
    assert kept == ["recent", "no_decided_at_kept_defensively"]


def test_filter_window_era_floor_excludes_dead_stream_rows(tmp_path):
    # Pre-registered dead-era exclusion (#1363): rows decided before the floor
    # are fabricated constants and must NOT enter the READY-gate diagnostics,
    # even when the trailing window would otherwise include them.
    from datetime import UTC, datetime

    now = datetime(2026, 7, 20, tzinfo=UTC)  # 90d window reaches back to April
    src = tmp_path / "src.jsonl"
    rows = [
        {"decided_at": "2026-07-17T12:00:00+00:00", "x": "post_fix_kept"},
        {"decided_at": "2026-07-10T00:00:00+00:00", "x": "dead_era_dropped"},
        {"decided_at": "2026-06-20T00:00:00+00:00", "x": "dead_era_dropped_2"},
        {"x": "no_decided_at_kept_defensively"},
    ]
    src.write_text("\n".join(json.dumps(r) for r in rows))
    dst = tmp_path / "dst.jsonl"
    n = watch.filter_window(src, dst, window_days=90, now=now, era_floor=watch.ERA_FLOOR_DEFAULT)
    kept = [json.loads(line)["x"] for line in dst.read_text().splitlines()]
    assert n == 2
    assert kept == ["post_fix_kept", "no_decided_at_kept_defensively"]


def test_filter_window_era_floor_none_preserves_legacy_behavior(tmp_path):
    from datetime import UTC, datetime

    now = datetime(2026, 7, 20, tzinfo=UTC)
    src = tmp_path / "src.jsonl"
    src.write_text(json.dumps({"decided_at": "2026-07-10T00:00:00+00:00", "x": "kept"}))
    dst = tmp_path / "dst.jsonl"
    n = watch.filter_window(src, dst, window_days=90, now=now, era_floor=None)
    assert n == 1
    # empty string (the CLI's ''-to-disable coercion target) is equally inert
    n = watch.filter_window(src, dst, window_days=90, now=now, era_floor="")
    assert n == 1


def test_filter_window_era_floor_boundary_seam(tmp_path):
    # The whole exclusion rests on ISO-lexicographic ordering at the seam:
    # a date-only floor is a PREFIX of same-day timestamps, so the row decided
    # exactly at floor-midnight is KEPT and one second before is DROPPED.
    from datetime import UTC, datetime

    now = datetime(2026, 7, 20, tzinfo=UTC)
    src = tmp_path / "src.jsonl"
    rows = [
        {"decided_at": "2026-07-16T00:00:00+00:00", "x": "at_floor_kept"},
        {"decided_at": "2026-07-15T23:59:59+00:00", "x": "before_floor_dropped"},
    ]
    src.write_text("\n".join(json.dumps(r) for r in rows))
    dst = tmp_path / "dst.jsonl"
    n = watch.filter_window(src, dst, window_days=90, now=now, era_floor="2026-07-16")
    kept = [json.loads(line)["x"] for line in dst.read_text().splitlines()]
    assert n == 1 and kept == ["at_floor_kept"]


def test_filter_window_era_floor_full_timestamp_form(tmp_path):
    from datetime import UTC, datetime

    now = datetime(2026, 7, 20, tzinfo=UTC)
    src = tmp_path / "src.jsonl"
    rows = [
        {"decided_at": "2026-07-16T13:00:00+00:00", "x": "after_kept"},
        {"decided_at": "2026-07-16T11:00:00+00:00", "x": "before_dropped"},
    ]
    src.write_text("\n".join(json.dumps(r) for r in rows))
    dst = tmp_path / "dst.jsonl"
    n = watch.filter_window(
        src, dst, window_days=90, now=now, era_floor="2026-07-16T12:00:00+00:00"
    )
    kept = [json.loads(line)["x"] for line in dst.read_text().splitlines()]
    assert n == 1 and kept == ["after_kept"]


def test_filter_window_era_floor_inert_when_window_cutoff_is_later(tmp_path):
    # a short window whose cutoff postdates the floor: max() picks the cutoff
    from datetime import UTC, datetime

    now = datetime(2026, 7, 20, tzinfo=UTC)  # 3d window -> cutoff 2026-07-17
    src = tmp_path / "src.jsonl"
    rows = [
        {"decided_at": "2026-07-18T00:00:00+00:00", "x": "in_window_kept"},
        {"decided_at": "2026-07-16T12:00:00+00:00", "x": "post_floor_but_outside_window"},
    ]
    src.write_text("\n".join(json.dumps(r) for r in rows))
    dst = tmp_path / "dst.jsonl"
    n = watch.filter_window(src, dst, window_days=3, now=now, era_floor="2026-07-16")
    kept = [json.loads(line)["x"] for line in dst.read_text().splitlines()]
    assert n == 1 and kept == ["in_window_kept"]


def test_filter_window_rejects_non_iso_era_floor(tmp_path):
    # garbage sorts after every real ISO timestamp -> would silently empty the
    # window and freeze the gate at false NOT-READY; must raise instead
    import pytest

    src = tmp_path / "src.jsonl"
    src.write_text(json.dumps({"decided_at": "2026-07-17T00:00:00+00:00"}))
    dst = tmp_path / "dst.jsonl"
    with pytest.raises(SystemExit, match="ISO-8601"):
        watch.filter_window(src, dst, window_days=90, era_floor="July 16")
