"""`run_backfill`'s future-snapshot filter — the thing that makes a weekly
in-season timer affordable.

`get_missing_snapshot_dates` works BACKWARDS from kickoff (opening =
kickoff−7d, closing = kickoff−1d), so mid-season the needed list is dominated
by dates that have not happened yet. Measured 2026-09-08: 146 needed for
season 2026, of which only 5 were <= today. The historical endpoint cannot
serve a future date, but each attempt still bills its credit — so a timer
without this filter would burn ~140 calls (~2,800 credits) every week to learn
nothing.

`max_snapshot_date` defaults to today in UTC, which makes the filter a no-op
for a genuinely historical backfill and only bites the in-season case.

Nothing here opens a database or makes a network call.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.domains.nfl.ingestion import backfill_odds


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Stub out the API, the DB and the pacing sleep; record fetched dates."""
    monkeypatch.setenv("ODDS_API_KEY", "TESTONLY_not_a_real_key")
    monkeypatch.setattr(backfill_odds, "PROGRESS_FILE", tmp_path / "progress.json")

    fake_db = MagicMock()
    # The end-of-run coverage report merges two frames on `season`.
    fake_db.fetch_dataframe.side_effect = [
        pd.DataFrame({"season": [2026], "games_with_odds": [1]}),
        pd.DataFrame({"season": [2026], "total": [272]}),
    ]
    monkeypatch.setattr(backfill_odds, "NFLDatabase", lambda *_a, **_k: fake_db)
    monkeypatch.setattr(backfill_odds.NFLDatabaseConfig, "from_env", classmethod(lambda cls: cls()))

    fetched: list[str] = []

    async def _fake_fetch(_client: Any, _key: str, snapshot_date: str, **_kw: Any) -> list[dict]:
        fetched.append(snapshot_date)
        return []

    monkeypatch.setattr(backfill_odds, "fetch_snapshot", _fake_fetch)

    async def _no_sleep(_secs: float) -> None:
        return None

    monkeypatch.setattr(backfill_odds.asyncio, "sleep", _no_sleep)
    return {"fetched": fetched, "db": fake_db}


def _set_needed(monkeypatch: pytest.MonkeyPatch, pairs: list[tuple[str, str]]) -> None:
    monkeypatch.setattr(backfill_odds, "get_missing_snapshot_dates", lambda _db, _s: list(pairs))


def test_future_snapshot_dates_are_deferred_past_ones_are_fetched(sandbox, monkeypatch):
    """The load-bearing assertion: with a cutoff of 2026-09-08, the two elapsed
    dates are fetched and the two future ones are not.

    Delete the filter in `run_backfill` and this reddens — all four dates get
    fetched.
    """
    _set_needed(
        monkeypatch,
        [
            ("2026-09-01", "opening"),
            ("2026-09-07", "closing"),
            ("2026-09-15", "opening"),  # future
            ("2026-12-20", "opening"),  # future
        ],
    )

    asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

    assert sandbox["fetched"] == ["2026-09-01", "2026-09-07"]


def test_the_cutoff_date_itself_is_inclusive(sandbox, monkeypatch):
    """`d <= cutoff`, not `<`. Today's snapshot is observable; excluding it
    would silently delay every opening line by one week."""
    _set_needed(monkeypatch, [("2026-09-08", "opening"), ("2026-09-09", "opening")])

    asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

    assert sandbox["fetched"] == ["2026-09-08"]


def test_all_future_returns_early_without_claiming_full_coverage(sandbox, monkeypatch, caplog):
    """When everything left is in the future there is nothing to fetch — but
    the run must NOT log "All games already have odds coverage!", which is how
    a starved feature stays invisible."""
    _set_needed(monkeypatch, [("2026-09-15", "opening"), ("2026-09-20", "closing")])

    with caplog.at_level("INFO"):
        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

    assert sandbox["fetched"] == []
    text = caplog.text
    assert "All games already have odds coverage" not in text
    assert "Nothing fetchable yet" in text
    sandbox["db"].close.assert_called_once()


def test_default_cutoff_is_today_utc(sandbox, monkeypatch):
    """Callers that never pass the keyword (the CLI, `sibyl ingest nfl
    odds-backfill`) still get future-safety — the default is today in UTC, so a
    date far in the future is dropped and a historical one is kept."""
    _set_needed(monkeypatch, [("2020-09-10", "opening"), ("2099-01-01", "opening")])

    asyncio.run(backfill_odds.run_backfill(seasons=[2020]))

    assert sandbox["fetched"] == ["2020-09-10"]


def test_existing_keyword_callers_still_work(sandbox, monkeypatch):
    """The signature stays backward-compatible: `_ingest_odds_backfill` in
    cli/ingest_cli.py calls `run_backfill(seasons=..., resume=True)`."""
    _set_needed(monkeypatch, [("2020-09-10", "opening")])

    asyncio.run(backfill_odds.run_backfill(seasons=[2020], dry_run=False, resume=True))

    assert sandbox["fetched"] == ["2020-09-10"]
