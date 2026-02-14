# NFL Module Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make sibyl's NFL domain module self-contained with full 386-feature extraction, XGBoost model inference, R+Python data ingestion, and PostgreSQL integration.

**Architecture:** 4 layers — Database (connection pool) → Features (8 consolidated modules, 386 features) → Model (3 XGBoost models) → Ingestion (R for nflverse, Python for APIs). All layers share a PostgreSQL connection pool to devdb01.

**Tech Stack:** Python (psycopg2, xgboost, numpy, pandas), R (nflfastR, nflreadr), PostgreSQL, The Odds API, ESPN API.

**Reference codebase:** `/home/dro/rice/nfl-analytics/` — read source files for exact SQL queries and feature computation logic when consolidating.

---

## Task 1: Update pyproject.toml with NFL Dependencies

**Files:**
- Modify: `pyproject.toml`

**Step 1: Add NFL optional dependencies**

In `pyproject.toml`, add to `[project.optional-dependencies]`:

```toml
nfl = [
    "xgboost>=2.0",
    "psycopg2-binary>=2.9",
    "numpy>=1.24",
    "pandas>=2.0",
]
```

Update the `dev` group to include `nfl`:

```toml
dev = [
    "pytest>=7.0",
    "pytest-asyncio>=0.21",
    "ruff>=0.1",
    "sibyl[nfl]",
]
```

**Step 2: Install updated deps**

Run: `cd /home/dro/rice/sibyl && uv pip install -e ".[dev]"`
Expected: Successfully installed xgboost, psycopg2-binary, numpy, pandas

**Step 3: Commit**

```bash
git add pyproject.toml
git commit -m "Add NFL optional dependencies (xgboost, psycopg2, numpy, pandas)"
```

---

## Task 2: Team Name Mapping

**Files:**
- Create: `src/sibyl/domains/nfl/teams.py`
- Test: `tests/unit/domains/nfl/test_teams.py`

**Step 1: Write the failing tests**

```python
"""Tests for NFL team name normalization."""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.teams import (
    CANONICAL_TEAMS,
    HISTORICAL_TEAMS,
    VALID_TEAMS,
    normalize_team,
    team_for_db,
)


class TestNormalizeTeam:
    def test_canonical_passthrough(self):
        assert normalize_team("KC") == "KC"
        assert normalize_team("SF") == "SF"

    def test_la_to_lar(self):
        assert normalize_team("LA") == "LAR"

    def test_sd_to_lac(self):
        assert normalize_team("SD") == "LAC"

    def test_oak_to_lv(self):
        assert normalize_team("OAK") == "LV"

    def test_stl_to_lar(self):
        assert normalize_team("STL") == "LAR"

    def test_case_insensitive(self):
        assert normalize_team("kc") == "KC"

    def test_invalid_team_raises(self):
        with pytest.raises(ValueError, match="Unknown team"):
            normalize_team("FAKE")


class TestTeamForDb:
    def test_lar_to_la(self):
        assert team_for_db("LAR") == "LA"

    def test_canonical_passthrough(self):
        assert team_for_db("KC") == "KC"

    def test_historical_passthrough(self):
        assert team_for_db("LA") == "LA"


class TestConstants:
    def test_32_canonical_teams(self):
        assert len(CANONICAL_TEAMS) == 32

    def test_valid_includes_historical(self):
        assert "OAK" in VALID_TEAMS
        assert "SD" in VALID_TEAMS

    def test_no_overlap(self):
        # Historical teams that relocated should map to different canonical names
        assert "LA" not in CANONICAL_TEAMS  # LA is historical, LAR is canonical
```

**Step 2: Run tests to verify they fail**

Run: `cd /home/dro/rice/sibyl && uv run pytest tests/unit/domains/nfl/test_teams.py -v`
Expected: FAIL (ImportError)

**Step 3: Implement teams.py**

Reference: `/home/dro/rice/nfl-analytics/py/utils/team_mapping.py`

```python
"""NFL team name normalization.

The nflverse database uses 'LA' for the Rams while models and Kalshi contracts
use 'LAR'. This module provides bidirectional mapping.
"""

from __future__ import annotations

CANONICAL_TEAMS: frozenset[str] = frozenset({
    "ARI", "ATL", "BAL", "BUF", "CAR", "CHI", "CIN", "CLE",
    "DAL", "DEN", "DET", "GB", "HOU", "IND", "JAX", "KC",
    "LAC", "LAR", "LV", "MIA", "MIN", "NE", "NO", "NYG",
    "NYJ", "PHI", "PIT", "SEA", "SF", "TB", "TEN", "WAS",
})

HISTORICAL_TEAMS: frozenset[str] = frozenset({"LA", "SD", "OAK", "STL"})

VALID_TEAMS: frozenset[str] = CANONICAL_TEAMS | HISTORICAL_TEAMS

_TO_CANONICAL: dict[str, str] = {
    "LA": "LAR",
    "SD": "LAC",
    "OAK": "LV",
    "STL": "LAR",
}

_TO_DB: dict[str, str] = {
    "LAR": "LA",
}


def normalize_team(team: str) -> str:
    """Normalize team abbreviation to canonical form (e.g., LA → LAR)."""
    upper = team.upper()
    if upper in _TO_CANONICAL:
        return _TO_CANONICAL[upper]
    if upper in CANONICAL_TEAMS:
        return upper
    raise ValueError(f"Unknown team: {team!r}")


def team_for_db(team: str) -> str:
    """Convert canonical team name to database form (e.g., LAR → LA)."""
    upper = team.upper()
    return _TO_DB.get(upper, upper)
```

**Step 4: Run tests to verify they pass**

Run: `cd /home/dro/rice/sibyl && uv run pytest tests/unit/domains/nfl/test_teams.py -v`
Expected: All PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/nfl/teams.py tests/unit/domains/nfl/test_teams.py
git commit -m "Add NFL team name normalization (LA↔LAR, SD→LAC, OAK→LV)"
```

---

## Task 3: Database Connection Pool

**Files:**
- Create: `src/sibyl/domains/nfl/db.py`
- Test: `tests/unit/domains/nfl/test_db.py`

**Step 1: Write the failing tests**

```python
"""Tests for NFL database connection pool."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig


class TestConfig:
    def test_defaults(self):
        config = NFLDatabaseConfig()
        assert config.host == "localhost"
        assert config.port == 5544
        assert config.dbname == "devdb01"

    def test_from_dict(self):
        config = NFLDatabaseConfig.from_dict({
            "host": "remote",
            "port": 5433,
            "dbname": "testdb",
        })
        assert config.host == "remote"
        assert config.port == 5433

    def test_env_var_override(self, monkeypatch):
        monkeypatch.setenv("DB_HOST", "envhost")
        monkeypatch.setenv("DB_PORT", "9999")
        config = NFLDatabaseConfig.from_env()
        assert config.host == "envhost"
        assert config.port == 9999


class TestNFLDatabase:
    def test_dsn_string(self):
        config = NFLDatabaseConfig(
            host="myhost", port=1234, dbname="mydb",
            user="me", password="secret",
        )
        db = NFLDatabase(config)
        assert "myhost" in db.dsn
        assert "1234" in db.dsn

    @patch("sibyl.domains.nfl.db.psycopg2")
    def test_get_connection(self, mock_pg):
        mock_pool = MagicMock()
        mock_pg.pool.ThreadedConnectionPool.return_value = mock_pool
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn

        db = NFLDatabase(NFLDatabaseConfig())
        db._ensure_pool()
        with db.get_connection() as conn:
            assert conn is mock_conn
        mock_pool.putconn.assert_called_once_with(mock_conn)

    @patch("sibyl.domains.nfl.db.psycopg2")
    def test_execute_query(self, mock_pg):
        mock_pool = MagicMock()
        mock_pg.pool.ThreadedConnectionPool.return_value = mock_pool
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_cursor.fetchall.return_value = [(1, "KC")]
        mock_cursor.description = [("id",), ("team",)]

        db = NFLDatabase(NFLDatabaseConfig())
        db._ensure_pool()
        rows = db.fetch_all("SELECT * FROM games WHERE team = %s", ("KC",))
        assert rows == [(1, "KC")]

    def test_close_without_pool(self):
        db = NFLDatabase(NFLDatabaseConfig())
        db.close()  # Should not raise
```

**Step 2: Run tests to verify they fail**

Run: `cd /home/dro/rice/sibyl && uv run pytest tests/unit/domains/nfl/test_db.py -v`
Expected: FAIL (ImportError)

**Step 3: Implement db.py**

```python
"""NFL database connection pool.

Wraps psycopg2 with a threaded connection pool shared across all
feature extractors and ingestion modules.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

import psycopg2
import psycopg2.pool

logger = logging.getLogger(__name__)


@dataclass
class NFLDatabaseConfig:
    host: str = "localhost"
    port: int = 5544
    dbname: str = "devdb01"
    user: str = "dro"
    password: str = "sicillionbillions"
    min_connections: int = 1
    max_connections: int = 10

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> NFLDatabaseConfig:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    @classmethod
    def from_env(cls) -> NFLDatabaseConfig:
        return cls(
            host=os.getenv("DB_HOST", "localhost"),
            port=int(os.getenv("DB_PORT", "5544")),
            dbname=os.getenv("DB_NAME", "devdb01"),
            user=os.getenv("DB_USER", "dro"),
            password=os.getenv("DB_PASSWORD", "sicillionbillions"),
        )


class NFLDatabase:
    """Thread-safe PostgreSQL connection pool for NFL data."""

    def __init__(self, config: NFLDatabaseConfig | None = None) -> None:
        self.config = config or NFLDatabaseConfig()
        self._pool: psycopg2.pool.ThreadedConnectionPool | None = None

    @property
    def dsn(self) -> str:
        c = self.config
        return f"host={c.host} port={c.port} dbname={c.dbname} user={c.user} password={c.password}"

    def _ensure_pool(self) -> None:
        if self._pool is None:
            self._pool = psycopg2.pool.ThreadedConnectionPool(
                self.config.min_connections,
                self.config.max_connections,
                self.dsn,
            )

    @contextmanager
    def get_connection(self) -> Iterator[Any]:
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            yield conn
        finally:
            self._pool.putconn(conn)

    def fetch_all(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[tuple[Any, ...]]:
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                return cur.fetchall()
        finally:
            self._pool.putconn(conn)

    def fetch_one(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> tuple[Any, ...] | None:
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                return cur.fetchone()
        finally:
            self._pool.putconn(conn)

    def fetch_dataframe(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> Any:
        """Execute query and return pandas DataFrame."""
        import pandas as pd

        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            return pd.read_sql_query(query, conn, params=params)
        finally:
            self._pool.putconn(conn)

    def execute(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> None:
        self._ensure_pool()
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
            conn.commit()
        finally:
            self._pool.putconn(conn)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
```

**Step 4: Run tests to verify they pass**

Run: `cd /home/dro/rice/sibyl && uv run pytest tests/unit/domains/nfl/test_db.py -v`
Expected: All PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/nfl/db.py tests/unit/domains/nfl/test_db.py
git commit -m "Add NFL database connection pool with ThreadedConnectionPool"
```

---

## Task 4: Database Schema

**Files:**
- Create: `src/sibyl/domains/nfl/ingestion/__init__.py`
- Create: `src/sibyl/domains/nfl/ingestion/schema.sql`

**Step 1: Write schema.sql**

Reference: Read the R ingestion scripts in `/home/dro/rice/nfl-analytics/R/ingestion/` to understand exact column names and types. Also read the actual database schema by running `\d games`, `\d plays`, etc. if accessible.

The schema should create all tables needed by the feature extractors. Key tables:

```sql
-- NFL Database Schema for Sibyl
-- Run: sibyl db init

-- Games table (schedules + results)
CREATE TABLE IF NOT EXISTS games (
    game_id TEXT PRIMARY KEY,
    season INTEGER NOT NULL,
    week INTEGER NOT NULL,
    game_type TEXT DEFAULT 'REG',
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    kickoff TIMESTAMPTZ,
    home_score INTEGER,
    away_score INTEGER,
    spread_close REAL,
    total_close REAL,
    home_moneyline INTEGER,
    away_moneyline INTEGER,
    result REAL,  -- home_score - away_score
    total REAL,   -- home_score + away_score
    overtime BOOLEAN DEFAULT FALSE,
    stadium TEXT,
    weather_temperature REAL,
    weather_wind_speed REAL,
    roof TEXT,
    surface TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_games_season_week ON games(season, week);
CREATE INDEX IF NOT EXISTS idx_games_teams ON games(home_team, away_team);

-- Play-by-play table
CREATE TABLE IF NOT EXISTS plays (
    play_id BIGINT,
    game_id TEXT NOT NULL REFERENCES games(game_id),
    season INTEGER NOT NULL,
    week INTEGER NOT NULL,
    posteam TEXT,
    defteam TEXT,
    play_type TEXT,
    quarter_seconds_remaining INTEGER,
    half_seconds_remaining INTEGER,
    game_seconds_remaining INTEGER,
    qtr INTEGER,
    down INTEGER,
    ydstogo INTEGER,
    yardline_100 INTEGER,
    yards_gained INTEGER,
    epa REAL,
    wpa REAL,
    success INTEGER,
    first_down INTEGER,
    pass INTEGER,
    rush INTEGER,
    interception INTEGER,
    fumble INTEGER,
    fumble_lost INTEGER,
    sack INTEGER,
    penalty INTEGER,
    penalty_yards INTEGER,
    air_yards REAL,
    yards_after_catch REAL,
    pass_length TEXT,
    pass_location TEXT,
    run_location TEXT,
    run_gap TEXT,
    score_differential INTEGER,
    no_huddle INTEGER,
    shotgun INTEGER,
    qb_hit INTEGER,
    touchdown INTEGER,
    field_goal_attempt INTEGER,
    field_goal_result TEXT,
    passer_player_id TEXT,
    rusher_player_id TEXT,
    receiver_player_id TEXT,
    PRIMARY KEY (game_id, play_id)
);

CREATE INDEX IF NOT EXISTS idx_plays_team ON plays(posteam, season, week);
CREATE INDEX IF NOT EXISTS idx_plays_defense ON plays(defteam, season, week);
CREATE INDEX IF NOT EXISTS idx_plays_game ON plays(game_id);
CREATE INDEX IF NOT EXISTS idx_plays_season_week ON plays(season, week);

-- NextGen Stats tables
CREATE TABLE IF NOT EXISTS nextgen_passing (
    player_id TEXT,
    season INTEGER,
    week INTEGER,
    team TEXT,
    attempts INTEGER,
    completions INTEGER,
    pass_yards INTEGER,
    pass_touchdowns INTEGER,
    interceptions INTEGER,
    avg_time_to_throw REAL,
    avg_completed_air_yards REAL,
    avg_intended_air_yards REAL,
    avg_air_yards_differential REAL,
    aggressiveness REAL,
    max_completed_air_distance REAL,
    avg_air_yards_to_sticks REAL,
    passer_rating REAL,
    completion_percentage REAL,
    expected_completion_percentage REAL,
    completion_percentage_above_expectation REAL,
    avg_air_distance REAL,
    max_air_distance REAL,
    PRIMARY KEY (player_id, season, week)
);

CREATE TABLE IF NOT EXISTS nextgen_rushing (
    player_id TEXT,
    season INTEGER,
    week INTEGER,
    team TEXT,
    carries INTEGER,
    rush_yards INTEGER,
    rush_touchdowns INTEGER,
    avg_time_to_los REAL,
    rush_attempts INTEGER,
    efficiency REAL,
    percent_attempts_gte_eight_defenders REAL,
    avg_rush_yards REAL,
    expected_rush_yards REAL,
    rush_yards_over_expected REAL,
    rush_yards_over_expected_per_att REAL,
    rush_pct_over_expected REAL,
    PRIMARY KEY (player_id, season, week)
);

CREATE TABLE IF NOT EXISTS nextgen_receiving (
    player_id TEXT,
    season INTEGER,
    week INTEGER,
    team TEXT,
    targets INTEGER,
    receptions INTEGER,
    rec_yards INTEGER,
    rec_touchdowns INTEGER,
    avg_cushion REAL,
    avg_separation REAL,
    avg_intended_air_yards REAL,
    percent_share_of_intended_air_yards REAL,
    avg_yac REAL,
    avg_expected_yac REAL,
    avg_yac_above_expectation REAL,
    PRIMARY KEY (player_id, season, week)
);

CREATE INDEX IF NOT EXISTS idx_ngs_passing_team ON nextgen_passing(team, season, week);
CREATE INDEX IF NOT EXISTS idx_ngs_rushing_team ON nextgen_rushing(team, season, week);
CREATE INDEX IF NOT EXISTS idx_ngs_receiving_team ON nextgen_receiving(team, season, week);

-- ESPN QBR
CREATE TABLE IF NOT EXISTS espn_qbr (
    player_id TEXT,
    season INTEGER,
    game_week INTEGER,
    team_abb TEXT,
    qbr_total REAL,
    pts_added REAL,
    pass REAL,
    run REAL,
    sack REAL,
    penalty REAL,
    raw_qbr REAL,
    qualified BOOLEAN DEFAULT TRUE,
    PRIMARY KEY (player_id, season, game_week)
);

CREATE INDEX IF NOT EXISTS idx_qbr_team ON espn_qbr(team_abb, season, game_week);

-- Odds history
CREATE TABLE IF NOT EXISTS odds_history (
    id SERIAL PRIMARY KEY,
    game_id TEXT NOT NULL REFERENCES games(game_id),
    bookmaker TEXT NOT NULL,
    market_type TEXT NOT NULL,  -- 'opening' or 'closing'
    spread REAL,
    total REAL,
    home_odds INTEGER,
    away_odds INTEGER,
    over_odds INTEGER,
    under_odds INTEGER,
    timestamp TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (game_id, bookmaker, market_type)
);

CREATE INDEX IF NOT EXISTS idx_odds_game ON odds_history(game_id);

-- Coaching staff
CREATE TABLE IF NOT EXISTS coaching_staff (
    team TEXT NOT NULL,
    season INTEGER NOT NULL,
    head_coach TEXT,
    offensive_coordinator TEXT,
    defensive_coordinator TEXT,
    PRIMARY KEY (team, season)
);

-- Injury aggregates (materialized view equivalent)
CREATE TABLE IF NOT EXISTS team_injury_load (
    team TEXT NOT NULL,
    season INTEGER NOT NULL,
    week INTEGER NOT NULL,
    total_injuries INTEGER DEFAULT 0,
    injury_severity_index REAL DEFAULT 0.0,
    qb_out BOOLEAN DEFAULT FALSE,
    key_position_out INTEGER DEFAULT 0,
    starter_injuries INTEGER DEFAULT 0,
    PRIMARY KEY (team, season, week)
);

CREATE INDEX IF NOT EXISTS idx_injury_team ON team_injury_load(team, season, week);

-- Semantic news (for LLM features)
CREATE TABLE IF NOT EXISTS semantic_news (
    id SERIAL PRIMARY KEY,
    team TEXT NOT NULL,
    season INTEGER NOT NULL,
    week INTEGER NOT NULL,
    source TEXT,
    headline TEXT,
    body TEXT,
    published_at TIMESTAMPTZ,
    sentiment_score REAL,
    injury_mentions TEXT[],
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_semantic_team ON semantic_news(team, season, week);
```

**Step 2: Create ingestion __init__.py**

```python
"""NFL data ingestion — R scripts for nflverse, Python for APIs."""
```

**Step 3: Commit**

```bash
git add src/sibyl/domains/nfl/ingestion/__init__.py src/sibyl/domains/nfl/ingestion/schema.sql
git commit -m "Add NFL database schema (games, plays, nextgen, qbr, odds, injuries)"
```

---

## Task 5: Play-Based Features (~120 features)

This is the largest module — consolidates TeamOffensiveFeatures, TeamDefensiveFeatures, PossessionValueFeatures, PlaycallingFeatures, and TurnoverLuckEngine from nfl-analytics.

**Files:**
- Create: `src/sibyl/domains/nfl/features/__init__.py`
- Create: `src/sibyl/domains/nfl/features/play_features.py`
- Test: `tests/unit/domains/nfl/features/__init__.py`
- Test: `tests/unit/domains/nfl/features/test_play_features.py`

**Step 1: Write failing tests**

Tests should mock the database. Use a helper that returns canned query results.

```python
"""Tests for play-based features (offense, defense, turnover luck, etc.)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.nfl.features.play_features import PlayFeatureExtractor

# Canned game IDs for a 4-week lookback
MOCK_GAME_IDS = ["2025_01_KC_BAL", "2025_02_KC_LV", "2025_03_KC_DEN", "2025_04_KC_LAC"]


def _mock_db_with_plays():
    """Create a mock NFLDatabase that returns realistic play-level aggregates."""
    db = MagicMock()
    # Mock fetch for game IDs
    db.fetch_all.return_value = [(gid,) for gid in MOCK_GAME_IDS]
    return db


class TestPlayFeatureExtractor:
    def test_init(self):
        db = MagicMock()
        extractor = PlayFeatureExtractor(db)
        assert extractor.lookback_window == 4

    def test_custom_lookback(self):
        db = MagicMock()
        extractor = PlayFeatureExtractor(db, lookback_window=8)
        assert extractor.lookback_window == 8


class TestOffensiveFeatures:
    def test_returns_expected_keys(self):
        db = _mock_db_with_plays()
        # Mock the aggregate query to return realistic values
        db.fetch_one.return_value = (
            0.05, 0.45, 0.12, 0.18, 0.38, 0.40,  # EPA, success, explosive, stuff, 1st down, 3rd down
            0.08, 0.02, 0.48, 0.42,  # pass EPA, rush EPA, pass success, rush success
            7.2, 4.5, 0.64, 0.06, 0.02, 0.04, 0.55,  # yards, completion, sack, TO, penalty, RZ TD
            30.5, 65, 24.0, 365, 240, 125, 0.35,  # TOP, plays, points, yards, pass/rush yards, scoring
        )
        # Mock consistency query
        db.fetch_all.side_effect = [
            [(gid,) for gid in MOCK_GAME_IDS],  # game_ids
            [(0.04,), (0.06,), (0.03,), (0.07,)],  # per-game EPAs for std
        ]
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_offensive("KC", 2025, 5)
        assert "off_epa_per_play" in features
        assert "off_success_rate" in features
        assert "off_pass_epa_per_play" in features
        assert "off_rush_epa_per_play" in features
        assert "off_epa_consistency_score" in features
        assert len(features) >= 27

    def test_missing_data_returns_defaults(self):
        db = _mock_db_with_plays()
        db.fetch_all.return_value = []  # No games found
        db.fetch_one.return_value = None
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_offensive("KC", 2025, 1)
        assert features["off_epa_per_play"] == 0.0
        assert features["off_success_rate"] == 0.45


class TestDefensiveFeatures:
    def test_returns_expected_keys(self):
        db = _mock_db_with_plays()
        db.fetch_one.return_value = (
            -0.03, 0.40, -0.05, -0.01, 0.03, 0.10,
            0.15, 0.35, 0.38, 0.50,
            6.8, 0.62, 0.40, 0.08, 0.06,
            4.2, 0.38, 20.0, 320, 210, 110, 0.30, 0.04, 0.25,
        )
        db.fetch_all.side_effect = [
            [(gid,) for gid in MOCK_GAME_IDS],
            [(-0.02,), (-0.04,), (-0.03,), (-0.05,)],
        ]
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_defensive("KC", 2025, 5)
        assert "def_epa_allowed_per_play" in features
        assert "def_turnover_rate" in features
        assert "def_sack_rate" in features
        assert len(features) >= 27


class TestTurnoverLuckFeatures:
    def test_returns_expected_keys(self):
        db = MagicMock()
        # Mock: 10 fumbles, 5 lost (50% recovery = expected), 3 INTs, 200 plays
        db.fetch_all.return_value = [
            (10, 5, 3, 200),  # last 3 games
            (18, 10, 6, 400),  # last 5 games
        ]
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_turnover_luck("KC", "BAL", 2025, 5)
        assert "to_home_fumble_recovery_rate_l5" in features
        assert "to_turnover_luck_diff" in features

    def test_expected_recovery_rate(self):
        db = MagicMock()
        # 10 fumbles, 7 lost = 30% recovery (below 50% expected)
        db.fetch_all.return_value = [
            (10, 7, 2, 150),
            (20, 14, 4, 300),
        ]
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_turnover_luck("KC", "BAL", 2025, 5)
        # Below-average recovery → positive regression expected
        assert features["to_home_fumble_recovery_rate_l5"] < 0.50
```

**Step 2: Run tests to verify they fail**

Run: `cd /home/dro/rice/sibyl && uv run pytest tests/unit/domains/nfl/features/test_play_features.py -v`
Expected: FAIL (ImportError)

**Step 3: Implement play_features.py**

Reference: Read these files from nfl-analytics for exact SQL queries and computation logic:
- `/home/dro/rice/nfl-analytics/py/features/team_offensive_features.py`
- `/home/dro/rice/nfl-analytics/py/features/team_defensive_features.py`
- `/home/dro/rice/nfl-analytics/py/features/possession_value.py`
- `/home/dro/rice/nfl-analytics/py/features/playcalling_features.py`
- `/home/dro/rice/nfl-analytics/py/features/turnover_luck.py`

The implementation should:
1. Query game_ids for the lookback window
2. Aggregate play-level EPA metrics with decay weighting
3. Compute consistency scores (std of per-game EPAs)
4. Return all features as a flat dict

Key constants:
```python
LOOKBACK_WINDOW = 4
DECAY_HALFLIFE = 4.0
EXPECTED_FUMBLE_RECOVERY_RATE = 0.50
EXPECTED_TURNOVERS_PER_GAME = 1.30
POINTS_PER_TURNOVER = 4.0
```

Default values when data is missing:
```python
DEFAULTS = {
    "off_epa_per_play": 0.0,
    "off_success_rate": 0.45,
    "off_points_per_game": 22.0,
    "def_epa_allowed_per_play": 0.0,
    "def_points_allowed_per_game": 22.0,
}
```

**Step 4: Run tests to verify they pass**

Run: `cd /home/dro/rice/sibyl && uv run pytest tests/unit/domains/nfl/features/test_play_features.py -v`
Expected: All PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/nfl/features/ tests/unit/domains/nfl/features/
git commit -m "Add play-based feature extraction (offense, defense, turnover luck)"
```

---

## Task 6: Tracking Features (~28 NextGen features)

**Files:**
- Create: `src/sibyl/domains/nfl/features/tracking_features.py`
- Test: `tests/unit/domains/nfl/features/test_tracking_features.py`

**Step 1: Write failing tests**

Test that the extractor queries NextGen tables and returns 23 features. Mock the database.

**Step 2: Implement tracking_features.py**

Reference: `/home/dro/rice/nfl-analytics/py/features/nextgen_features.py`

Key queries:
- `nextgen_passing` → time_to_throw, cpoe, aggressiveness, adot
- `nextgen_rushing` → efficiency, ryoe, stacked_box_rate
- `nextgen_receiving` → separation, yac_above_expectation, cushion

Feature names match nfl-analytics exactly (10 offensive + 10 defensive + 3 context).

Return NaN for pre-2016 games (no NextGen data before 2016).

**Step 3–5: Verify + commit**

```bash
git commit -m "Add NextGen tracking feature extraction (23 NGS metrics)"
```

---

## Task 7: QBR Features (~18 features)

**Files:**
- Create: `src/sibyl/domains/nfl/features/qbr_features.py`
- Test: `tests/unit/domains/nfl/features/test_qbr_features.py`

**Step 1: Write failing tests**

Test that the extractor queries `espn_qbr` table and computes 4-week averages, season averages, and ANY/A.

**Step 2: Implement qbr_features.py**

Reference: `/home/dro/rice/nfl-analytics/py/features/qbr_features.py`

Key computation — ANY/A formula:
```python
any_a = (pass_yds + 20 * pass_td - 45 * interceptions - sack_yds) / (attempts + sacks)
```

Feature names: `qbr_4wk_avg`, `qbr_pts_added_4wk`, `qbr_season_avg`, `qbr_season_pts_added`, `qbr_pass_component_4wk`, `qbr_run_component_4wk`, `qbr_sack_component_4wk`, `qbr_consistency`, `qb_any_a_4wk`, `qb_qualified`

**Step 3–5: Verify + commit**

```bash
git commit -m "Add QBR feature extraction (ESPN QBR + ANY/A)"
```

---

## Task 8: Opponent-Adjusted Features (~69 features)

**Files:**
- Create: `src/sibyl/domains/nfl/features/opponent_features.py`
- Test: `tests/unit/domains/nfl/features/test_opponent_features.py`

**Step 1: Write failing tests**

Test opponent adjustment formula: `adjusted_epa = raw_epa - (league_avg + opponent_def_epa)`.

**Step 2: Implement opponent_features.py**

Reference:
- `/home/dro/rice/nfl-analytics/py/features/opponent_adjusted_features.py`
- `/home/dro/rice/nfl-analytics/py/features/opponent_strength.py`

Consolidates:
1. **DVOA-style adjustments** (7 features): Adjust raw EPA by opponent quality
2. **Strength of Victory/Schedule** (24 features): Recursive opponent graph
3. **Additional opponent-adjusted metrics** (38 features): Pass/rush splits, situational

Key constants:
```python
LOOKBACK_WINDOW = 8
DECAY_HALFLIFE = 4.0
```

**Step 3–5: Verify + commit**

```bash
git commit -m "Add opponent-adjusted feature extraction (DVOA, SoV/SoS)"
```

---

## Task 9: Situational Features (~27 features)

**Files:**
- Create: `src/sibyl/domains/nfl/features/situational_features.py`
- Test: `tests/unit/domains/nfl/features/test_situational_features.py`

**Step 1: Write failing tests**

Test primetime detection from kickoff times, coaching continuity, rest days.

**Step 2: Implement situational_features.py**

Reference:
- `/home/dro/rice/nfl-analytics/py/features/primetime_features.py`
- `/home/dro/rice/nfl-analytics/py/features/oc_features.py`
- `/home/dro/rice/nfl-analytics/py/features/dc_features.py`

Consolidates:
1. **Primetime** (9 features): TNF/SNF/MNF detection from kickoff DOW+hour
2. **Coaching** (9 features): OC/DC continuity, new coach flags
3. **Rest** (6 features): Days since last game, bye week, short week
4. **Injury** (3 features): Team injury load from `team_injury_load` table

Primetime slot encoding:
```python
SLOT_MAP = {"TNF": 1, "SNF": 2, "MNF": 3, "LATE_AFTERNOON": 4, "EARLY_SUNDAY": 5, "OTHER": 0}
```

**Step 3–5: Verify + commit**

```bash
git commit -m "Add situational features (primetime, coaching, rest, injuries)"
```

---

## Task 10: Market Features (~12 features)

**Files:**
- Create: `src/sibyl/domains/nfl/features/market_features.py`
- Test: `tests/unit/domains/nfl/features/test_market_features.py`

**Step 1: Write failing tests**

Test line movement computation from opening/closing odds.

**Step 2: Implement market_features.py**

Reference: `/home/dro/rice/nfl-analytics/py/features/line_movement_features.py`

Features: `spread_movement`, `total_movement`, `sharp_indicator`, `reverse_line_move`, `consensus_spread`, `spread_dispersion`, etc.

Key constants:
```python
SHARP_MOVEMENT_THRESHOLD = 1.5
MIN_BOOKS_FOR_CONSENSUS = 3
```

**Step 3–5: Verify + commit**

```bash
git commit -m "Add market features (line movement, sharp money indicators)"
```

---

## Task 11: Synthetic Features (~37 features)

**Files:**
- Create: `src/sibyl/domains/nfl/features/synthetic_features.py`
- Test: `tests/unit/domains/nfl/features/test_synthetic_features.py`

**Step 1: Write failing tests**

Test derived feature computations (these are pure math on top of other features, no DB queries).

**Step 2: Implement synthetic_features.py**

Reference:
- `/home/dro/rice/nfl-analytics/py/features/synthetic_interaction_features.py`
- `/home/dro/rice/nfl-analytics/py/features/synthetic_momentum_features.py`
- `/home/dro/rice/nfl-analytics/py/features/research_driven_features.py`

Key formulas:
```python
qb_ol_synergy = (qb_any_a - LEAGUE_AVG_ANY_A) * (time_to_throw - LEAGUE_AVG_TTT)
defensive_balance = abs(pass_epa_allowed - rush_epa_allowed) * consistency
explosive_mismatch = off_explosive_rate / max(def_explosive_allowed, 0.01)
```

These features take the output of other extractors as input (no direct DB access).

**Step 3–5: Verify + commit**

```bash
git commit -m "Add synthetic features (interaction, momentum, research-driven)"
```

---

## Task 12: Semantic Features (~38 features)

**Files:**
- Create: `src/sibyl/domains/nfl/features/semantic_features.py`
- Test: `tests/unit/domains/nfl/features/test_semantic_features.py`

**Step 1: Write failing tests**

Test LLM feature extraction with mocked Ollama/LLM backend.

**Step 2: Implement semantic_features.py**

Reference: `/home/dro/rice/nfl-analytics/py/semantic/` directory

This is the most complex module. It:
1. Reads news articles from `semantic_news` table
2. Runs sentiment analysis via LLM (Ollama `qwen3:8b` or MLX fallback)
3. Extracts injury mentions via NER
4. Computes temporal derivatives (velocity, acceleration, half-life decay)

Features per team (17 each = 34) + 4 matchup features:
- Sentiment (24h, 7d trend, confidence)
- Injury NER (mentions, severity, key player risk)
- Media buzz (volume, trend)
- Public overreaction indicators

**Graceful degradation:** If no LLM is available, return NaN for all 38 features and log a warning. The model handles NaN gracefully (XGBoost native missing value support).

**Step 3–5: Verify + commit**

```bash
git commit -m "Add semantic features (LLM sentiment, injury NER, media buzz)"
```

---

## Task 13: Feature Orchestrator

**Files:**
- Create: `src/sibyl/domains/nfl/features/extractor.py`
- Test: `tests/unit/domains/nfl/features/test_extractor.py`

**Step 1: Write failing tests**

```python
"""Tests for the NFL feature orchestrator."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor


class TestNFLFeatureExtractor:
    def test_extract_returns_dict(self):
        db = MagicMock()
        extractor = NFLFeatureExtractor(db)
        # Mock all sub-extractors
        with patch.object(extractor, '_extract_all') as mock:
            mock.return_value = {"feat_1": 0.5, "feat_2": 0.3}
            features = extractor.extract("KC", "BAL", 2025, 5)
            assert isinstance(features, dict)

    def test_feature_count(self):
        """All 8 modules should contribute to 386 total features."""
        db = MagicMock()
        extractor = NFLFeatureExtractor(db)
        # This is an integration-style test — in unit tests, we verify structure
        assert extractor.expected_feature_count == 386

    def test_graceful_degradation(self):
        """If a sub-extractor fails, return NaN features, don't crash."""
        db = MagicMock()
        extractor = NFLFeatureExtractor(db)
        with patch.object(extractor, '_extract_all') as mock:
            mock.side_effect = Exception("DB down")
            features = extractor.extract("KC", "BAL", 2025, 5)
            # Should return defaults, not raise
            assert isinstance(features, dict)

    def test_caching(self):
        db = MagicMock()
        extractor = NFLFeatureExtractor(db)
        with patch.object(extractor, '_extract_all') as mock:
            mock.return_value = {"feat_1": 0.5}
            extractor.extract("KC", "BAL", 2025, 5)
            extractor.extract("KC", "BAL", 2025, 5)  # Cached
            assert mock.call_count == 1

    def test_cache_miss_different_params(self):
        db = MagicMock()
        extractor = NFLFeatureExtractor(db)
        with patch.object(extractor, '_extract_all') as mock:
            mock.return_value = {"feat_1": 0.5}
            extractor.extract("KC", "BAL", 2025, 5)
            extractor.extract("KC", "BAL", 2025, 6)  # Different week
            assert mock.call_count == 2
```

**Step 2: Implement extractor.py**

The orchestrator:
1. Creates all 8 sub-extractors, sharing the same `NFLDatabase` instance
2. Calls each extractor for `(home_team, away_team, season, week)`
3. Merges results with home/away prefixes where needed
4. Computes derived features (offensive_mismatch, defensive_mismatch, pace_difference)
5. Validates completeness (warns if feature count doesn't match expected)
6. Caches by `(home_team, away_team, season, week)` with 5-minute TTL

```python
class NFLFeatureExtractor:
    CACHE_TTL = 300  # 5 minutes
    expected_feature_count = 386

    def __init__(self, db: NFLDatabase) -> None:
        self.db = db
        self._play = PlayFeatureExtractor(db)
        self._tracking = TrackingFeatureExtractor(db)
        self._qbr = QBRFeatureExtractor(db)
        self._opponent = OpponentFeatureExtractor(db)
        self._situational = SituationalFeatureExtractor(db)
        self._market = MarketFeatureExtractor(db)
        self._synthetic = SyntheticFeatureExtractor()
        self._semantic = SemanticFeatureExtractor(db)
        self._cache: dict[tuple, tuple[dict, float]] = {}

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        cache_key = (home_team, away_team, season, week)
        now = time.time()
        if cache_key in self._cache:
            features, ts = self._cache[cache_key]
            if now - ts < self.CACHE_TTL:
                return features
        try:
            features = self._extract_all(home_team, away_team, season, week)
        except Exception:
            logger.exception("Feature extraction failed, returning defaults")
            features = self._default_features()
        self._cache[cache_key] = (features, now)
        return features
```

**Step 3–5: Verify + commit**

```bash
git commit -m "Add NFL feature orchestrator (8 modules, caching, graceful degradation)"
```

---

## Task 14: XGBoost Model

**Files:**
- Modify: `src/sibyl/domains/nfl/model.py` (replace stub)
- Copy: model artifacts from nfl-analytics
- Test: `tests/unit/domains/nfl/test_model.py` (update existing)

**Step 1: Copy model artifacts**

```bash
mkdir -p /home/dro/rice/sibyl/src/sibyl/domains/nfl/models/game_outcome_v2/
cp /home/dro/rice/nfl-analytics/models/production/game_outcome_v2/*.json \
   /home/dro/rice/sibyl/src/sibyl/domains/nfl/models/game_outcome_v2/
```

Add to `pyproject.toml`:
```toml
[tool.hatch.build.targets.wheel]
packages = ["src/sibyl"]

[tool.hatch.build]
include = ["src/sibyl/**/*.json"]
```

**Step 2: Write failing tests**

Test that the model loads artifacts, makes predictions, and handles missing features.

**Step 3: Rewrite model.py**

Reference: `/home/dro/rice/nfl-analytics/py/models/game_outcome_model_fixed.py`

The model:
1. Loads 3 XGBoost models from bundled JSON artifacts
2. `predict()` calls `NFLFeatureExtractor`, prepares feature vector in training order (from `feature_names.json`), runs inference
3. Returns `{'spread': float, 'total': float, 'win_prob': float, 'spread_std': float, 'total_std': float}`
4. `train()` method for retraining from database

Input validation:
```python
if home_team not in VALID_TEAMS:
    raise ValueError(f"Invalid home_team: {home_team}")
if not (1 <= week <= 22):
    raise ValueError(f"Invalid week: {week}")
```

**Step 4–5: Verify + commit**

```bash
git commit -m "Replace model stub with production XGBoost inference + bundled artifacts"
```

---

## Task 15: R Ingestion Scripts

**Files:**
- Copy + adapt: R scripts from nfl-analytics
- Create: `src/sibyl/domains/nfl/ingestion/ingest_pbp.R`
- Create: `src/sibyl/domains/nfl/ingestion/ingest_current_season.R`
- Create: `src/sibyl/domains/nfl/ingestion/ingest_injuries.R`
- Create: `src/sibyl/domains/nfl/ingestion/ingest_tracking.R`

**Step 1: Copy R scripts**

```bash
cp /home/dro/rice/nfl-analytics/R/ingestion/ingest_pbp.R \
   /home/dro/rice/sibyl/src/sibyl/domains/nfl/ingestion/
cp /home/dro/rice/nfl-analytics/R/ingestion/ingest_current_season.R \
   /home/dro/rice/sibyl/src/sibyl/domains/nfl/ingestion/
cp /home/dro/rice/nfl-analytics/R/ingestion/ingest_injuries.R \
   /home/dro/rice/sibyl/src/sibyl/domains/nfl/ingestion/
```

**Step 2: Adapt scripts**

- Update DB connection params to read from environment variables (matching sibyl.toml config)
- Add command-line argument parsing for `--season`, `--week`
- Add error handling and logging
- Create `ingest_tracking.R` if it doesn't exist (for NextGen data)

**Step 3: Commit**

```bash
git commit -m "Add R ingestion scripts (play-by-play, schedules, injuries, tracking)"
```

---

## Task 16: Python Ingestion (Odds, Scores, QBR)

**Files:**
- Create: `src/sibyl/domains/nfl/ingestion/odds_ingest.py`
- Create: `src/sibyl/domains/nfl/ingestion/scores_ingest.py`
- Create: `src/sibyl/domains/nfl/ingestion/qbr_ingest.py`
- Test: `tests/unit/domains/nfl/ingestion/test_odds_ingest.py`
- Test: `tests/unit/domains/nfl/ingestion/test_scores_ingest.py`

**Step 1: Write failing tests**

Test API response parsing with mocked httpx responses.

**Step 2: Implement odds_ingest.py**

Reference: `/home/dro/rice/nfl-analytics/py/data/odds_update_service.py`

```python
@dataclass
class OddsConfig:
    api_key: str  # From ODDS_API_KEY env var
    base_url: str = "https://api.the-odds-api.com/v4"
    sport: str = "americanfootball_nfl"
    bookmakers: list[str] = field(default_factory=lambda: [
        "draftkings", "fanduel", "betmgm", "caesars", "pinnacle"
    ])

async def fetch_odds(config: OddsConfig, season: int, week: int) -> list[dict]:
    """Fetch odds from The Odds API and upsert to database."""
```

**Step 3: Implement scores_ingest.py**

Reference: `/home/dro/rice/nfl-analytics/py/data/update_live_scores.py`

ESPN API endpoint (public, no auth): fetch game scores and update `games` table.

**Step 4: Implement qbr_ingest.py**

ESPN QBR API scraper → `espn_qbr` table.

**Step 5: Verify + commit**

```bash
git commit -m "Add Python ingestion (Odds API, ESPN scores, ESPN QBR)"
```

---

## Task 17: CLI Integration

**Files:**
- Modify: `src/sibyl/cli/__init__.py`

**Step 1: Add `ingest` and `db` commands**

```python
@app.command()
def ingest(
    domain: str = typer.Argument(..., help="Domain (nfl)"),
    source: str = typer.Argument(..., help="Data source (pbp, odds, scores, injuries, tracking, qbr)"),
    season: int = typer.Option(None, help="NFL season year"),
    week: int = typer.Option(None, help="NFL week number"),
    live: bool = typer.Option(False, help="Enable live mode for scores"),
):
    """Ingest data for a domain."""

@app.command()
def db(
    action: str = typer.Argument(..., help="Action (init, status)"),
):
    """Database management."""
```

R scripts called via `subprocess.run(["Rscript", script_path, "--season", str(season)])`.

**Step 2: Verify CLI**

Run: `cd /home/dro/rice/sibyl && uv run sibyl ingest --help`
Expected: Shows ingest command with domain, source, season, week options

**Step 3: Commit**

```bash
git commit -m "Add sibyl ingest and db CLI commands"
```

---

## Task 18: Wire Plugin

**Files:**
- Modify: `src/sibyl/domains/nfl/plugin.py`
- Modify: `src/sibyl/domains/nfl/__init__.py`

**Step 1: Update NFLDomainPlugin**

Wire the full feature extractor and model into the plugin:

```python
class NFLDomainPlugin(DomainPlugin):
    name = "nfl"

    def __init__(self, config: dict | None = None):
        self._config = config or {}
        self._db: NFLDatabase | None = None
        self._model: NFLPredictionModel | None = None

    def configure(self, config: dict) -> None:
        self._config = config
        db_config = NFLDatabaseConfig.from_dict(config.get("database", {}))
        self._db = NFLDatabase(db_config)
        model_dir = config.get("model_dir")
        self._model = NFLPredictionModel(db=self._db, model_dir=model_dir)

    def get_model(self) -> NFLPredictionModel:
        if self._model is None:
            self._model = NFLPredictionModel()
        return self._model

    def get_parser(self) -> NFLContractParser:
        return NFLContractParser()

    def get_feature_groups(self) -> dict:
        return NFL_FEATURE_GROUPS
```

**Step 2: Verify existing tests still pass**

Run: `cd /home/dro/rice/sibyl && uv run pytest tests/unit/domains/nfl/ -v`
Expected: All existing + new tests PASS

**Step 3: Commit**

```bash
git commit -m "Wire NFLDomainPlugin to full feature extractor and model"
```

---

## Task 19: Full Test Suite Verification

**Step 1: Run all tests**

```bash
cd /home/dro/rice/sibyl && uv run pytest tests/ -o "addopts=" -q
```

Expected: ~700+ tests passing (595 existing + ~100+ new)

**Step 2: Run import checks**

```bash
python -c "from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor; print('OK')"
python -c "from sibyl.domains.nfl.model import NFLPredictionModel; print('OK')"
python -c "from sibyl.domains.nfl.db import NFLDatabase; print('OK')"
python -c "from sibyl.domains.nfl.teams import normalize_team; print('OK')"
```

**Step 3: Verify no stale imports**

```bash
rg "from py\." src/ tests/  # Should return 0 results (except intentional optional imports)
```

**Step 4: Final commit if any fixes needed**

---

## Execution Order

```
Task 1  (pyproject.toml)     — foundation
Task 2  (teams.py)           — foundation
Task 3  (db.py)              — foundation
Task 4  (schema.sql)         — foundation
  ↓
Task 5  (play_features)      ─┐
Task 6  (tracking_features)   │
Task 7  (qbr_features)        │ parallelizable
Task 8  (opponent_features)    │
Task 9  (situational_features) │
Task 10 (market_features)      │
Task 11 (synthetic_features)   │
Task 12 (semantic_features)   ─┘
  ↓
Task 13 (extractor.py)       — depends on all feature modules
Task 14 (model.py)           — depends on extractor
  ↓
Task 15 (R ingestion)        ─┐ parallelizable with 13-14
Task 16 (Python ingestion)   ─┘
  ↓
Task 17 (CLI)                — depends on ingestion
Task 18 (plugin wiring)      — depends on model + extractor
Task 19 (verification)       — final
```

Tasks 5-12 are independent and can be dispatched as parallel agents.
Tasks 15-16 are independent of 13-14 and can run in parallel.
