"""`sibyl ingest nfl all` must write parent tables before child tables.

THE DEFECT THIS LOCKS DOWN (verified against production 2026-08-01)::

    season | games | plays
    2026   | 272   | 0
    2025   | 285   | 0
    2024   | 285   | 49,492
    2023   | 285   | 49,665

Two full seasons of play-by-play were gone AT REST. Mechanism:
``ingest_current_season.R`` does ``DELETE FROM games WHERE season = N``, and
``schema.sql`` declares ``plays.game_id REFERENCES games(game_id) ON DELETE
CASCADE`` (and ``participation`` cascades off ``plays``). ``_ingest_all`` ran
``ingest_pbp.R`` FIRST and ``ingest_current_season.R`` SECOND — so every
Tuesday the ingest loaded ~50k plays and then, ~2 minutes later, cascade-deleted
every one of them while re-inserting 285 games rows. Steady state:
current-season ``plays`` = 0, which silently zeroed the entire EPA /
success-rate / explosive-play / third-down feature family.

Parents first, children after.
"""

from __future__ import annotations

import io
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from rich.console import Console

from sibyl.cli import ingest_cli

_INGESTION_DIR = Path(ingest_cli.__file__).resolve().parent.parent / "domains" / "nfl" / "ingestion"

# Realistic full-season magnitudes (2024 actuals, per the production query above).
_GAMES_PER_SEASON = 285
_PLAYS_PER_SEASON = 49_492
_PARTICIPATION_PER_SEASON = 39_000


@dataclass
class _FakeNflDb:
    """In-memory stand-in for ``games``/``plays``/``participation``.

    Models the ONE thing that matters here: the ``ON DELETE CASCADE`` chain
    ``games -> plays -> participation`` declared in ``schema.sql``. Deleting a
    season's ``games`` rows takes its ``plays`` and ``participation`` rows with
    them.
    """

    games: dict[int, int] = field(default_factory=dict)
    plays: dict[int, int] = field(default_factory=dict)
    participation: dict[int, int] = field(default_factory=dict)
    fk_rejections: list[str] = field(default_factory=list)

    def replace_games(self, season: int, n: int) -> None:
        """DELETE FROM games WHERE season = N; INSERT ... — cascades to children."""
        self.games.pop(season, None)
        self.plays.pop(season, None)  # ON DELETE CASCADE
        self.participation.pop(season, None)  # ON DELETE CASCADE (via plays)
        self.games[season] = n

    def replace_plays(self, season: int, n: int) -> None:
        # An INSERT whose parent row is absent raises in Postgres; here it is
        # recorded and dropped so the run continues and the *table counts* stay
        # the assertion surface (a raise would mask them behind a traceback).
        if season not in self.games:
            self.fk_rejections.append(f"plays:{season}")
            return
        self.plays[season] = n

    def replace_participation(self, season: int, n: int) -> None:
        if season not in self.plays:
            self.fk_rejections.append(f"participation:{season}")
            return
        self.participation[season] = n


def _fake_rscript(db: _FakeNflDb, season: int, calls: list[str]):
    """Stand in for ``subprocess.run(["Rscript", <script>, ...])``.

    Each fake script performs the same table writes its real counterpart does,
    against the fake DB. No R, no Postgres, no network.
    """

    def _run(cmd, **_kwargs):  # noqa: ANN001, ANN003
        name = Path(cmd[1]).name
        calls.append(name)
        if name == "ingest_current_season.R":
            db.replace_games(season, _GAMES_PER_SEASON)
        elif name == "ingest_pbp.R":
            db.replace_plays(season, _PLAYS_PER_SEASON)
        elif name == "ingest_bulk.R":
            db.replace_participation(season, _PARTICIPATION_PER_SEASON)
        return subprocess.CompletedProcess(cmd, 0)

    return _run


def _quiet_console() -> Console:
    return Console(file=io.StringIO(), force_terminal=False, width=200)


@pytest.fixture
def seeded_db() -> _FakeNflDb:
    """State at the start of a routine weekly run: last week's data is already in."""
    db = _FakeNflDb()
    db.replace_games(2026, 272)
    db.replace_plays(2026, 45_000)
    db.replace_participation(2026, 35_000)
    return db


def test_all_run_does_not_cascade_delete_the_plays_it_just_wrote(
    monkeypatch, seeded_db: _FakeNflDb
) -> None:
    """The regression test for the 2026-08-01 zeroed-plays defect.

    With the pre-fix order (pbp then schedule) this ends with plays = 0 for the
    current season, exactly as production showed.
    """
    calls: list[str] = []
    monkeypatch.setattr(subprocess, "run", _fake_rscript(seeded_db, 2026, calls))

    ingest_cli._ingest_all(_INGESTION_DIR, 2026, _quiet_console())

    assert seeded_db.games.get(2026, 0) == _GAMES_PER_SEASON
    assert seeded_db.plays.get(2026, 0) == _PLAYS_PER_SEASON, (
        "the schedule script cascade-deleted the plays that pbp wrote earlier in "
        f"the same run (call order was: {calls})"
    )


def test_all_run_leaves_participation_populated(monkeypatch, seeded_db: _FakeNflDb) -> None:
    """`participation` hangs off `plays`, so it is collateral in the same cascade."""
    calls: list[str] = []
    monkeypatch.setattr(subprocess, "run", _fake_rscript(seeded_db, 2026, calls))

    ingest_cli._ingest_all(_INGESTION_DIR, 2026, _quiet_console())

    assert seeded_db.participation.get(2026, 0) == _PARTICIPATION_PER_SEASON, (
        f"participation was cascade-deleted (call order was: {calls})"
    )


def test_schedule_script_is_ordered_before_every_child_table_script() -> None:
    """The ordering invariant, stated directly against the declared constant."""
    order = list(ingest_cli.NFL_ALL_INGEST_SCRIPTS)
    parent = order.index("ingest_current_season.R")  # writes `games`
    assert parent < order.index("ingest_pbp.R"), "games must be written before plays"
    assert parent < order.index("ingest_bulk.R"), "games must be written before participation"
    assert order.index("ingest_pbp.R") < order.index("ingest_bulk.R"), (
        "plays must be written before participation"
    )


def test_every_listed_script_exists_on_disk() -> None:
    """A typo'd filename is skipped with a yellow warning — i.e. silently dropped."""
    missing = [n for n in ingest_cli.NFL_ALL_INGEST_SCRIPTS if not (_INGESTION_DIR / n).exists()]
    assert missing == []


def test_all_run_invokes_every_listed_script_in_declared_order(
    monkeypatch, seeded_db: _FakeNflDb
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(subprocess, "run", _fake_rscript(seeded_db, 2026, calls))

    ingest_cli._ingest_all(_INGESTION_DIR, 2026, _quiet_console())

    assert calls == list(ingest_cli.NFL_ALL_INGEST_SCRIPTS)


def test_player_game_stats_refresh_runs_after_pbp_and_before_bulk(monkeypatch, tmp_path) -> None:
    """plays is delete-then-insert every Tuesday; the matview must be rebuilt AFTER
    ingest_pbp.R and before bulk (participation cascades off plays)."""
    order: list[str] = []

    class _R:  # subprocess.run stand-in
        returncode = 0

    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **kw: order.append(Path(cmd[1]).name) or _R()
    )
    monkeypatch.setattr(
        ingest_cli,
        "refresh_player_game_stats",
        lambda db=None: order.append("REFRESH player_game_stats"),
    )
    for s in ingest_cli.NFL_ALL_INGEST_SCRIPTS:
        (tmp_path / s).write_text("")

    ingest_cli._ingest_all(tmp_path, None, _quiet_console())

    assert (
        order.index("ingest_pbp.R")
        < order.index("REFRESH player_game_stats")
        < order.index("ingest_bulk.R")
    )
