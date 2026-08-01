"""`scripts/backfill_nfl_plays.py` — restore the play-by-play the cascade destroyed.

The ordering + guard fixes stop the bleed; they do not bring back the two
seasons already gone (2025 and 2026 held 285/272 games and ZERO plays at rest on
2026-08-01). This script re-runs the pbp ingest for named seasons and then
*checks its own work* — an ingest that exits 0 having written nothing is exactly
the failure mode that produced the defect, so "exit 0" is not the acceptance
signal. Row counts are.

Only pure logic is exercised here; nothing in this file opens a database or
spawns Rscript.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# scripts/ is not an importable package — load the module by path. It must be
# registered in sys.modules BEFORE exec_module: @dataclass resolves annotations
# through sys.modules[cls.__module__].
_SCRIPT = Path(__file__).resolve().parents[5] / "scripts" / "backfill_nfl_plays.py"
_spec = importlib.util.spec_from_file_location("backfill_nfl_plays", _SCRIPT)
assert _spec and _spec.loader
backfill = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = backfill
_spec.loader.exec_module(backfill)


# --- season parsing ----------------------------------------------------------


def test_parse_seasons_accepts_comma_list() -> None:
    assert backfill.parse_seasons("2025,2026") == [2025, 2026]


def test_parse_seasons_tolerates_whitespace_and_dedupes() -> None:
    assert backfill.parse_seasons(" 2026 , 2025 ,2026 ") == [2025, 2026]


def test_parse_seasons_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        backfill.parse_seasons("2025,twenty-six")


def test_parse_seasons_rejects_implausible_year() -> None:
    with pytest.raises(ValueError):
        backfill.parse_seasons("1066")


# --- preflight ---------------------------------------------------------------


def test_preflight_refuses_a_season_with_no_parent_games_rows() -> None:
    """`plays.game_id` has an FK to `games` — no parents, no possible insert."""
    ok, reason = backfill.preflight(backfill.SeasonCounts(season=2026, games=0, plays=0))
    assert ok is False
    assert "games" in reason.lower()


def test_preflight_passes_when_parents_exist() -> None:
    ok, _ = backfill.preflight(backfill.SeasonCounts(season=2026, games=272, plays=0))
    assert ok is True


# --- acceptance --------------------------------------------------------------


def test_acceptance_fails_when_plays_still_zero() -> None:
    """The whole point: 285 games and 0 plays is the defect, not a success.

    The floor is pinned to 0.0 deliberately, so the per-game plausibility check
    CANNOT be what fails this — only the explicit zero-plays branch can. Without
    that pinning the test passes even if the zero-plays branch is deleted.
    """
    ok, reason = backfill.acceptance(
        backfill.SeasonCounts(season=2025, games=285, plays=0), min_plays_per_game=0.0
    )
    assert ok is False
    assert "0 plays" in reason


def test_acceptance_fails_on_an_implausibly_small_load() -> None:
    """A partial load (one week's worth) must not be reported as a restored season."""
    ok, reason = backfill.acceptance(backfill.SeasonCounts(season=2025, games=285, plays=2_000))
    assert ok is False
    assert "per game" in reason.lower()


def test_acceptance_passes_on_a_full_season() -> None:
    """2024 actuals: 49,492 plays across 285 games = 173.7 plays/game."""
    ok, _ = backfill.acceptance(backfill.SeasonCounts(season=2024, games=285, plays=49_492))
    assert ok is True


def test_acceptance_threshold_is_configurable() -> None:
    counts = backfill.SeasonCounts(season=2026, games=100, plays=12_000)  # 120/game
    assert backfill.acceptance(counts, min_plays_per_game=100.0)[0] is True
    assert backfill.acceptance(counts, min_plays_per_game=150.0)[0] is False


# --- command construction ----------------------------------------------------


def test_ingest_command_targets_one_season_of_pbp_only() -> None:
    """It must NOT invoke the schedule script — that is the thing that cascades."""
    cmd = backfill.build_ingest_command(2025, rscript="Rscript")
    assert cmd[0] == "Rscript"
    assert Path(cmd[1]).name == "ingest_pbp.R"
    assert cmd[2:] == ["--season", "2025"]
    assert not any("current_season" in str(part) for part in cmd)


def test_ingest_script_path_exists() -> None:
    cmd = backfill.build_ingest_command(2025, rscript="Rscript")
    assert Path(cmd[1]).exists()


# --- reporting / exit code ---------------------------------------------------


def test_summarize_exit_code_is_nonzero_when_any_season_fails() -> None:
    results = [
        backfill.SeasonResult(
            season=2025,
            before=backfill.SeasonCounts(2025, 285, 0),
            after=backfill.SeasonCounts(2025, 285, 49_000),
            ok=True,
            reason="ok",
        ),
        backfill.SeasonResult(
            season=2026,
            before=backfill.SeasonCounts(2026, 272, 0),
            after=backfill.SeasonCounts(2026, 272, 0),
            ok=False,
            reason="0 plays",
        ),
    ]
    assert backfill.exit_code(results) == 1


def test_summarize_exit_code_is_zero_when_all_seasons_pass() -> None:
    results = [
        backfill.SeasonResult(
            season=2025,
            before=backfill.SeasonCounts(2025, 285, 0),
            after=backfill.SeasonCounts(2025, 285, 49_000),
            ok=True,
            reason="ok",
        ),
    ]
    assert backfill.exit_code(results) == 0


def test_exit_code_is_nonzero_on_an_empty_run() -> None:
    """Nothing attempted is not the same as everything succeeded."""
    assert backfill.exit_code([]) == 1


# --- dry run -----------------------------------------------------------------


def test_dry_run_never_shells_out(monkeypatch) -> None:
    """`--dry-run` must be provably read-only: no subprocess, ever."""
    import subprocess as _subprocess

    def _boom(*_a, **_k):
        raise AssertionError("--dry-run must not execute the ingest")

    monkeypatch.setattr(_subprocess, "run", _boom)

    result = backfill.run_season(
        2025,
        before=backfill.SeasonCounts(2025, 285, 0),
        read_counts=lambda season: backfill.SeasonCounts(season, 285, 0),
        dry_run=True,
        rscript="Rscript",
    )
    assert result.ok is True
    assert "dry-run" in result.reason.lower()


def test_wet_run_reports_failure_when_ingest_leaves_zero_plays(monkeypatch) -> None:
    import subprocess as _subprocess

    monkeypatch.setattr(
        _subprocess, "run", lambda *a, **k: _subprocess.CompletedProcess(a[0] if a else [], 0)
    )

    result = backfill.run_season(
        2025,
        before=backfill.SeasonCounts(2025, 285, 0),
        read_counts=lambda season: backfill.SeasonCounts(season, 285, 0),
        dry_run=False,
        rscript="Rscript",
    )
    assert result.ok is False, "an ingest that exited 0 but wrote nothing must NOT pass acceptance"
