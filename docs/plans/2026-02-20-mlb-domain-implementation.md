# MLB Domain Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add MLB as the 4th domain plugin with parser, model, PostgreSQL schema, data fetchers, 6 feature extractors (~80 features), and trainer.

**Architecture:** NFL-parallel — PostgreSQL storage, game-based samples, multi-model XGBoost trainer (win/spread/total). MLB Stats API + pybaseball for data. Plugin pattern mirrors NFL exactly.

**Tech Stack:** Python, psycopg2, httpx, pybaseball, XGBoost, pandas, pytest

---

### Task 1: Contract Parser

**Files:**
- Create: `src/sibyl/domains/mlb/__init__.py`
- Create: `src/sibyl/domains/mlb/parser.py`
- Test: `tests/unit/domains/mlb/__init__.py`
- Test: `tests/unit/domains/mlb/test_parser.py`

**Step 1: Write the failing tests**

```python
# tests/unit/domains/mlb/__init__.py
# (empty)

# tests/unit/domains/mlb/test_parser.py
"""Tests for MLB contract parser."""

import pytest

from sibyl.domains.mlb.parser import MLBContractParser


@pytest.fixture
def parser():
    return MLBContractParser()


class TestCanHandle:
    def test_win_contract(self, parser):
        assert parser.can_handle("KXMLB-26-WIN-NYY")

    def test_spread_contract(self, parser):
        assert parser.can_handle("KXMLB-26-SPREAD-NYY-1.5")

    def test_total_contract(self, parser):
        assert parser.can_handle("KXMLB-26-TOTAL-O8.5")

    def test_world_series(self, parser):
        assert parser.can_handle("KXMLB-26-WS-NYY")

    def test_pennant(self, parser):
        assert parser.can_handle("KXMLB-26-PENNANT-AL-NYY")

    def test_division(self, parser):
        assert parser.can_handle("KXMLB-26-DIV-ALE-NYY")

    def test_rejects_nfl(self, parser):
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_rejects_crypto(self, parser):
        assert not parser.can_handle("KXBTC-260215-T95000")

    def test_rejects_empty(self, parser):
        assert not parser.can_handle("")

    def test_case_insensitive(self, parser):
        assert parser.can_handle("kxmlb-26-WIN-NYY")


class TestParseWin:
    def test_basic(self, parser):
        meta = parser.parse("KXMLB-26-WIN-NYY")
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "win"
        assert meta.extra["team"] == "NYY"
        assert meta.extra["season"] == 2026

    def test_two_char_team(self, parser):
        meta = parser.parse("KXMLB-25-WIN-SF")
        assert meta.extra["team"] == "SF"
        assert meta.extra["season"] == 2025

    def test_game_key(self, parser):
        meta = parser.parse("KXMLB-26-WIN-LAD")
        assert "game_key" in meta.extra


class TestParseSpread:
    def test_basic(self, parser):
        meta = parser.parse("KXMLB-26-SPREAD-NYY-1.5")
        assert meta.contract_type == "spread"
        assert meta.extra["team"] == "NYY"
        assert meta.extra["line"] == 1.5
        assert meta.extra["season"] == 2026

    def test_negative_line(self, parser):
        meta = parser.parse("KXMLB-26-SPREAD-BOS--1.5")
        assert meta.extra["line"] == -1.5


class TestParseTotal:
    def test_over(self, parser):
        meta = parser.parse("KXMLB-26-TOTAL-O8.5")
        assert meta.contract_type == "total"
        assert meta.extra["line"] == 8.5
        assert meta.extra["direction"] == "over"

    def test_under(self, parser):
        meta = parser.parse("KXMLB-26-TOTAL-U7.5")
        assert meta.extra["direction"] == "under"
        assert meta.extra["line"] == 7.5


class TestParseFutures:
    def test_world_series(self, parser):
        meta = parser.parse("KXMLB-26-WS-NYY")
        assert meta.contract_type == "world_series"
        assert meta.extra["team"] == "NYY"

    def test_pennant(self, parser):
        meta = parser.parse("KXMLB-26-PENNANT-AL-NYY")
        assert meta.contract_type == "pennant"
        assert meta.extra["league"] == "AL"
        assert meta.extra["team"] == "NYY"

    def test_division(self, parser):
        meta = parser.parse("KXMLB-26-DIV-ALE-NYY")
        assert meta.contract_type == "division"
        assert meta.extra["division"] == "ALE"
        assert meta.extra["team"] == "NYY"


class TestParseEdgeCases:
    def test_unknown_returns_none(self, parser):
        assert parser.parse("KXMLB-26-UNKNOWN-NYY") is None

    def test_malformed_returns_none(self, parser):
        assert parser.parse("KXMLB") is None
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/mlb/test_parser.py -v`
Expected: FAIL (ImportError — module doesn't exist yet)

**Step 3: Write implementation**

```python
# src/sibyl/domains/mlb/__init__.py
"""MLB domain plugin for Sibyl prediction market trading."""

from sibyl.domains.mlb.parser import MLBContractParser

__all__ = [
    "MLBContractParser",
]

# src/sibyl/domains/mlb/parser.py
"""
MLB contract ID parser for Kalshi prediction markets.

Parses Kalshi MLB contract IDs into structured metadata:

Game-level:
    Win:    KXMLB-{YY}-WIN-{TEAM}
    Spread: KXMLB-{YY}-SPREAD-{TEAM}-{LINE}
    Total:  KXMLB-{YY}-TOTAL-{O|U}{LINE}

Futures:
    World Series:   KXMLB-{YY}-WS-{TEAM}
    Pennant:        KXMLB-{YY}-PENNANT-{AL|NL}-{TEAM}
    Division:       KXMLB-{YY}-DIV-{DIV}-{TEAM}
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

MLB_PREFIX = "KXMLB"

_WIN_PATTERN = re.compile(
    r"KXMLB-(\d{2})-WIN-([A-Z]{2,3})$", re.IGNORECASE
)
_SPREAD_PATTERN = re.compile(
    r"KXMLB-(\d{2})-SPREAD-([A-Z]{2,3})-([-\d.]+)$", re.IGNORECASE
)
_TOTAL_PATTERN = re.compile(
    r"KXMLB-(\d{2})-TOTAL-([OU])([\d.]+)$", re.IGNORECASE
)
_WS_PATTERN = re.compile(
    r"KXMLB-(\d{2})-WS-([A-Z]{2,3})$", re.IGNORECASE
)
_PENNANT_PATTERN = re.compile(
    r"KXMLB-(\d{2})-PENNANT-(AL|NL)-([A-Z]{2,3})$", re.IGNORECASE
)
_DIV_PATTERN = re.compile(
    r"KXMLB-(\d{2})-DIV-([A-Z]+)-([A-Z]{2,3})$", re.IGNORECASE
)


class MLBContractParser(ContractParser):
    """Parses Kalshi MLB contract IDs into structured metadata."""

    def can_handle(self, contract_id: str) -> bool:
        return contract_id.upper().startswith(MLB_PREFIX)

    def parse(self, contract_id: str) -> ContractMetadata | None:
        m = _WIN_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
            return ContractMetadata(
                domain="mlb", contract_type="win", raw_id=contract_id,
                extra={"team": team, "season": year,
                       "game_key": f"{year}-WIN-{team}"},
            )

        m = _SPREAD_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
            line = float(m.group(3))
            return ContractMetadata(
                domain="mlb", contract_type="spread", raw_id=contract_id,
                extra={"team": team, "season": year, "line": line,
                       "game_key": f"{year}-SPREAD-{team}-{line}"},
            )

        m = _TOTAL_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            direction = "over" if m.group(2).upper() == "O" else "under"
            line = float(m.group(3))
            return ContractMetadata(
                domain="mlb", contract_type="total", raw_id=contract_id,
                extra={"season": year, "line": line, "direction": direction,
                       "game_key": f"{year}-TOTAL-{direction[0].upper()}{line}"},
            )

        m = _WS_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
            return ContractMetadata(
                domain="mlb", contract_type="world_series", raw_id=contract_id,
                extra={"team": team, "season": year,
                       "game_key": f"{year}-WS-{team}"},
            )

        m = _PENNANT_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            league = m.group(2).upper()
            team = m.group(3).upper()
            return ContractMetadata(
                domain="mlb", contract_type="pennant", raw_id=contract_id,
                extra={"team": team, "league": league, "season": year,
                       "game_key": f"{year}-PENNANT-{league}-{team}"},
            )

        m = _DIV_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            division = m.group(2).upper()
            team = m.group(3).upper()
            return ContractMetadata(
                domain="mlb", contract_type="division", raw_id=contract_id,
                extra={"team": team, "division": division, "season": year,
                       "game_key": f"{year}-DIV-{division}-{team}"},
            )

        return None
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/domains/mlb/test_parser.py -v`
Expected: ALL PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/mlb/__init__.py src/sibyl/domains/mlb/parser.py \
    tests/unit/domains/mlb/__init__.py tests/unit/domains/mlb/test_parser.py
git commit -m "Add MLB contract parser with 6 contract types"
```

---

### Task 2: Plugin + Model Skeleton

**Files:**
- Create: `src/sibyl/domains/mlb/plugin.py`
- Create: `src/sibyl/domains/mlb/model.py`
- Modify: `src/sibyl/domains/mlb/__init__.py`
- Test: `tests/unit/domains/mlb/test_plugin.py`
- Test: `tests/unit/domains/mlb/test_model.py`

**Step 1: Write the failing tests**

```python
# tests/unit/domains/mlb/test_plugin.py
"""Tests for MLB domain plugin."""

import pytest

from sibyl.domains.mlb.plugin import MLBDomainPlugin


class TestMLBDomainPlugin:
    def test_name(self):
        plugin = MLBDomainPlugin()
        assert plugin.name == "mlb"

    def test_get_parser(self):
        plugin = MLBDomainPlugin()
        parser = plugin.get_parser()
        assert parser.can_handle("KXMLB-26-WIN-NYY")

    def test_get_model(self):
        plugin = MLBDomainPlugin()
        model = plugin.get_model()
        assert model is not None

    def test_get_prediction_context_empty(self):
        plugin = MLBDomainPlugin()
        from sibyl.domains.base import ContractMetadata
        meta = ContractMetadata(domain="mlb", contract_type="win",
                                raw_id="KXMLB-26-WIN-NYY", extra={})
        ctx = plugin.get_prediction_context(meta)
        assert isinstance(ctx, dict)

    def test_get_prediction_context_with_config(self):
        plugin = MLBDomainPlugin(config={"season": 2026})
        from sibyl.domains.base import ContractMetadata
        meta = ContractMetadata(domain="mlb", contract_type="win",
                                raw_id="KXMLB-26-WIN-NYY", extra={})
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026

    def test_configure(self):
        plugin = MLBDomainPlugin()
        plugin.configure({"model_dir": "models/mlb_v1", "season": 2025})
        assert plugin._config["season"] == 2025


# tests/unit/domains/mlb/test_model.py
"""Tests for MLB prediction model."""

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.mlb.model import MLBPredictionModel


@pytest.fixture
def model():
    return MLBPredictionModel(model_dir="")


class TestMLBPredictionModel:
    def test_predict_returns_float(self, model):
        meta = ContractMetadata(domain="mlb", contract_type="win",
                                raw_id="KXMLB-26-WIN-NYY",
                                extra={"team": "NYY", "season": 2026})
        prob = model.predict("KXMLB-26-WIN-NYY", meta)
        assert isinstance(prob, float)
        assert 0.0 <= prob <= 1.0

    def test_predict_full_returns_dict(self, model):
        meta = ContractMetadata(domain="mlb", contract_type="win",
                                raw_id="KXMLB-26-WIN-NYY",
                                extra={"team": "NYY", "season": 2026})
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert "probability" in result
        assert "confidence" in result

    def test_predict_unknown_type_returns_half(self, model):
        meta = ContractMetadata(domain="mlb", contract_type="world_series",
                                raw_id="KXMLB-26-WS-NYY",
                                extra={"team": "NYY", "season": 2026})
        result = model.predict_full("KXMLB-26-WS-NYY", meta)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0

    def test_load_missing_dir_is_noop(self, model):
        # Model with no artifacts should not crash on load
        model.load()

    def test_unload_is_noop(self, model):
        model.unload()
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/mlb/test_plugin.py tests/unit/domains/mlb/test_model.py -v`
Expected: FAIL (ImportError)

**Step 3: Write implementation**

```python
# src/sibyl/domains/mlb/plugin.py
"""MLB domain plugin for Sibyl."""

from __future__ import annotations

from typing import Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.mlb.parser import MLBContractParser


class MLBDomainPlugin(DomainPlugin):
    """MLB domain plugin — XGBoost game-level predictions."""

    def __init__(self, model_dir: str = "", config: dict[str, Any] | None = None) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = MLBContractParser()
        self._model: MLBPredictionModel | None = None
        self._db: Any = None

    @property
    def name(self) -> str:
        return "mlb"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            self._model = MLBPredictionModel(
                model_dir=self._model_dir,
                db=self._db,
            )
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        ctx: dict[str, Any] = {}
        if "season" in self._config:
            ctx["season"] = self._config["season"]
        if "game_date" in self._config:
            ctx["game_date"] = self._config["game_date"]
        return ctx

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]
        db_config = config.get("database")
        if db_config:
            from sibyl.domains.mlb.db import MLBDatabase
            self._db = MLBDatabase(db_config)
        self._model = None


# src/sibyl/domains/mlb/model.py
"""MLB prediction model — XGBoost (win, spread, total)."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel

logger = logging.getLogger(__name__)

# Fallback std devs for run margin and total runs (MLB historical)
DEFAULT_SPREAD_STD = 3.8  # MLB run margin std ~3.8 runs
DEFAULT_TOTAL_STD = 3.2   # MLB total runs std ~3.2 runs


def _normal_cdf(x: float) -> float:
    """Standard normal CDF via erfc."""
    return 0.5 * math.erfc(-x / math.sqrt(2))


class MLBPredictionModel(PredictionModel):
    """MLB XGBoost model: win probability, spread, and total."""

    def __init__(self, model_dir: str = "", db: Any = None) -> None:
        self._model_dir = model_dir
        self._db = db
        self._spread_model: Any = None
        self._total_model: Any = None
        self._win_model: Any = None
        self._feature_names: list[str] = []
        self._spread_std = DEFAULT_SPREAD_STD
        self._total_std = DEFAULT_TOTAL_STD
        self._loaded = False
        self._extractor: Any = None

    def load(self) -> None:
        if not self._model_dir:
            return
        model_path = Path(self._model_dir)
        if not model_path.exists():
            logger.warning("MLB model dir not found: %s", self._model_dir)
            return

        try:
            import xgboost as xgb
        except ImportError:
            logger.warning("xgboost not installed, MLB model unavailable")
            return

        win_path = model_path / "win_prob_model.json"
        spread_path = model_path / "spread_model.json"
        total_path = model_path / "total_model.json"
        features_path = model_path / "feature_names.json"
        meta_path = model_path / "metadata.json"

        if win_path.exists():
            self._win_model = xgb.XGBClassifier()
            self._win_model.load_model(str(win_path))
        if spread_path.exists():
            self._spread_model = xgb.XGBRegressor()
            self._spread_model.load_model(str(spread_path))
        if total_path.exists():
            self._total_model = xgb.XGBRegressor()
            self._total_model.load_model(str(total_path))
        if features_path.exists():
            self._feature_names = json.loads(features_path.read_text())
        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
            self._spread_std = meta.get("spread_std", DEFAULT_SPREAD_STD)
            self._total_std = meta.get("total_std", DEFAULT_TOTAL_STD)

        self._loaded = bool(self._win_model)
        if self._loaded:
            logger.info("MLB model loaded from %s (%d features)",
                        self._model_dir, len(self._feature_names))

    def predict(self, contract_id: str, metadata: ContractMetadata,
                **context: Any) -> float:
        result = self.predict_full(contract_id, metadata, **context)
        return result["probability"]

    def predict_full(self, contract_id: str, metadata: ContractMetadata,
                     **context: Any) -> dict[str, Any]:
        ct = metadata.contract_type
        # Futures stubs — no model for these yet
        if ct in ("world_series", "pennant", "division"):
            return {"probability": 0.5, "confidence": 0.0}

        if not self._loaded:
            return {"probability": 0.5, "confidence": 0.0}

        # Feature extraction would go here (lazy init extractor)
        # For now, return base rate
        return {"probability": 0.5, "confidence": 0.0}

    def _contract_probability(
        self, contract_type: str, home_win_prob: float,
        home_spread: float, total_runs: float,
        extra: dict[str, Any],
    ) -> float:
        if contract_type == "win":
            return home_win_prob

        if contract_type == "spread":
            line = extra.get("line", 0.0)
            z = (home_spread + line) / self._spread_std
            return max(0.01, min(0.99, _normal_cdf(z)))

        if contract_type == "total":
            line = extra.get("line", 8.5)
            direction = extra.get("direction", "over")
            z = (total_runs - line) / self._total_std
            p_over = _normal_cdf(z)
            return max(0.01, min(0.99, p_over if direction == "over" else 1 - p_over))

        return 0.5
```

Update `__init__.py`:

```python
# src/sibyl/domains/mlb/__init__.py
"""MLB domain plugin for Sibyl prediction market trading."""

from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.mlb.parser import MLBContractParser
from sibyl.domains.mlb.plugin import MLBDomainPlugin

__all__ = [
    "MLBDomainPlugin",
    "MLBPredictionModel",
    "MLBContractParser",
]
```

**Step 4: Run tests**

Run: `uv run pytest tests/unit/domains/mlb/ -v`
Expected: ALL PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/mlb/plugin.py src/sibyl/domains/mlb/model.py \
    src/sibyl/domains/mlb/__init__.py \
    tests/unit/domains/mlb/test_plugin.py tests/unit/domains/mlb/test_model.py
git commit -m "Add MLB plugin and model skeleton"
```

---

### Task 3: Database Schema + MLBDatabase Class

**Files:**
- Create: `src/sibyl/domains/mlb/schema.sql`
- Create: `src/sibyl/domains/mlb/db.py`
- Test: `tests/unit/domains/mlb/test_db.py`

**Step 1: Write the failing tests**

```python
# tests/unit/domains/mlb/test_db.py
"""Tests for MLB database layer."""

from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.mlb.db import MLBDatabase


class TestMLBDatabase:
    def test_construction(self):
        db = MLBDatabase({
            "host": "localhost", "port": 5544,
            "dbname": "devdb01", "user": "postgres", "password": "postgres",
        })
        assert db is not None

    def test_fetch_dataframe_returns_dataframe(self):
        db = MLBDatabase({
            "host": "localhost", "port": 5544,
            "dbname": "devdb01", "user": "postgres", "password": "postgres",
        })
        # Mock the pool to avoid real DB connections
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [(1, "NYY", 100)]
        mock_cursor.description = [("id",), ("team",), ("wins",)]
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_conn.__enter__ = lambda s: mock_conn
        mock_conn.__exit__ = MagicMock(return_value=False)

        with patch.object(db, '_get_conn', return_value=mock_conn):
            df = db.fetch_dataframe("SELECT 1")
            assert len(df) == 1

    def test_schema_sql_exists(self):
        from pathlib import Path
        schema = Path(__file__).resolve().parents[4] / "src" / "sibyl" / "domains" / "mlb" / "schema.sql"
        assert schema.exists()

    def test_schema_has_all_tables(self):
        from pathlib import Path
        schema = Path(__file__).resolve().parents[4] / "src" / "sibyl" / "domains" / "mlb" / "schema.sql"
        content = schema.read_text()
        for table in ["mlb_games", "mlb_standings", "mlb_rosters",
                       "mlb_batting_stats", "mlb_pitching_stats", "mlb_statcast"]:
            assert table in content, f"Missing table: {table}"
```

**Step 2: Run tests to verify failure**

Run: `uv run pytest tests/unit/domains/mlb/test_db.py -v`

**Step 3: Write implementation**

`schema.sql` — copy from design doc (the full CREATE TABLE statements).

`db.py`:
```python
# src/sibyl/domains/mlb/db.py
"""MLB database layer — psycopg2 connection pool + query helpers."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"


class MLBDatabase:
    """PostgreSQL interface for MLB data.

    Mirrors NFLDatabase: psycopg2 pool, fetch_dataframe(), execute().
    """

    def __init__(self, config: dict[str, Any]) -> None:
        self._config = config
        self._pool = None

    def _get_pool(self):
        if self._pool is None:
            import psycopg2.pool
            self._pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=1, maxconn=4,
                host=self._config.get("host", "localhost"),
                port=self._config.get("port", 5544),
                dbname=self._config.get("dbname", "devdb01"),
                user=self._config.get("user", "postgres"),
                password=self._config.get("password", "postgres"),
            )
        return self._pool

    @contextmanager
    def _get_conn(self):
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            yield conn
        finally:
            pool.putconn(conn)

    def fetch_dataframe(self, query: str, params: tuple | None = None) -> pd.DataFrame:
        with self._get_conn() as conn:
            return pd.read_sql(query, conn, params=params)

    def execute(self, query: str, params: tuple | None = None) -> None:
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
            conn.commit()

    def execute_many(self, query: str, params_list: list[tuple]) -> None:
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(query, params_list)
            conn.commit()

    def ensure_schema(self) -> None:
        sql = _SCHEMA_PATH.read_text()
        with self._get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()
        logger.info("MLB schema ensured")

    def close(self) -> None:
        if self._pool:
            self._pool.closeall()
            self._pool = None
```

**Step 4: Run tests**

Run: `uv run pytest tests/unit/domains/mlb/test_db.py -v`

**Step 5: Commit**

```bash
git add src/sibyl/domains/mlb/schema.sql src/sibyl/domains/mlb/db.py \
    tests/unit/domains/mlb/test_db.py
git commit -m "Add MLB database schema and connection layer"
```

---

### Task 4: MLB Stats API Fetcher

**Files:**
- Create: `src/sibyl/domains/mlb/data/__init__.py`
- Create: `src/sibyl/domains/mlb/data/fetcher.py`
- Test: `tests/unit/domains/mlb/test_fetcher.py`

**Step 1: Write the failing tests**

```python
# tests/unit/domains/mlb/test_fetcher.py
"""Tests for MLB Stats API fetcher."""

from unittest.mock import AsyncMock, patch, MagicMock

import pytest

from sibyl.domains.mlb.data.fetcher import MLBFetcher


@pytest.fixture
def fetcher():
    return MLBFetcher()


class TestFetchSchedule:
    def test_parse_schedule_response(self, fetcher):
        """Test parsing a real-shaped MLB Stats API schedule response."""
        raw = {
            "dates": [{
                "date": "2025-04-01",
                "games": [{
                    "gamePk": 745123,
                    "gameDate": "2025-04-01T18:10:00Z",
                    "status": {"detailedState": "Final"},
                    "teams": {
                        "home": {
                            "team": {"abbreviation": "NYY"},
                            "score": 5,
                            "probablePitcher": {"id": 123456},
                        },
                        "away": {
                            "team": {"abbreviation": "BOS"},
                            "score": 3,
                            "probablePitcher": {"id": 654321},
                        },
                    },
                    "venue": {"name": "Yankee Stadium"},
                    "dayNight": "night",
                    "doubleHeader": "N",
                    "gameNumber": 1,
                    "seriesGameNumber": 1,
                    "gamesInSeries": 3,
                }],
            }],
        }
        games = fetcher._parse_schedule(raw, season=2025)
        assert len(games) == 1
        g = games[0]
        assert g["game_id"] == 745123
        assert g["home_team"] == "NYY"
        assert g["away_team"] == "BOS"
        assert g["home_score"] == 5
        assert g["away_score"] == 3


class TestFetchStandings:
    def test_parse_standings_response(self, fetcher):
        raw = {
            "records": [{
                "division": {"abbreviation": "ALE"},
                "league": {"abbreviation": "AL"},
                "teamRecords": [{
                    "team": {"abbreviation": "NYY"},
                    "wins": 60, "losses": 40,
                    "runDifferential": 55,
                    "gamesBack": "-",
                }],
            }],
        }
        standings = fetcher._parse_standings(raw, season=2025)
        assert len(standings) == 1
        assert standings[0]["team"] == "NYY"
        assert standings[0]["division"] == "ALE"


class TestTeamAbbreviations:
    def test_all_30_teams_mapped(self, fetcher):
        assert len(fetcher.TEAM_MAP) == 30
```

**Step 2: Run tests to verify failure**

**Step 3: Write implementation**

```python
# src/sibyl/domains/mlb/data/__init__.py
# (empty)

# src/sibyl/domains/mlb/data/fetcher.py
"""MLB Stats API client.

Fetches game schedules, boxscores, standings, rosters, and player stats
from the official MLB Stats API (statsapi.mlb.com).
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MLB_API_BASE = "https://statsapi.mlb.com/api/v1"


class MLBFetcher:
    """Client for the MLB Stats API."""

    # MLB team ID -> standard abbreviation mapping
    TEAM_MAP: dict[int, str] = {
        108: "LAA", 109: "AZ", 110: "BAL", 111: "BOS", 112: "CHC",
        113: "CIN", 114: "CLE", 115: "COL", 116: "DET", 117: "HOU",
        118: "KC", 119: "LAD", 120: "WSH", 121: "NYM", 133: "OAK",
        134: "PIT", 135: "SD", 136: "SEA", 137: "SF", 138: "STL",
        139: "TB", 140: "TEX", 141: "TOR", 142: "MIN", 143: "PHI",
        144: "ATL", 145: "CWS", 146: "MIA", 147: "NYY", 158: "MIL",
    }

    def __init__(self, timeout: float = 30.0) -> None:
        self._timeout = timeout

    def _get(self, endpoint: str, params: dict | None = None) -> dict:
        url = f"{MLB_API_BASE}{endpoint}"
        with httpx.Client(timeout=self._timeout) as client:
            resp = client.get(url, params=params or {})
            resp.raise_for_status()
            return resp.json()

    def fetch_schedule(self, season: int) -> list[dict[str, Any]]:
        raw = self._get("/schedule", params={
            "sportId": 1, "season": season,
            "gameType": "R",  # Regular season
            "hydrate": "probablePitcher,team",
        })
        return self._parse_schedule(raw, season)

    def _parse_schedule(self, raw: dict, season: int) -> list[dict[str, Any]]:
        games = []
        for date_entry in raw.get("dates", []):
            game_date = date_entry.get("date")
            for g in date_entry.get("games", []):
                home = g.get("teams", {}).get("home", {})
                away = g.get("teams", {}).get("away", {})
                home_team_info = home.get("team", {})
                away_team_info = away.get("team", {})
                home_pitcher = home.get("probablePitcher", {})
                away_pitcher = away.get("probablePitcher", {})

                games.append({
                    "game_id": g["gamePk"],
                    "season": season,
                    "game_date": game_date,
                    "home_team": home_team_info.get("abbreviation", ""),
                    "away_team": away_team_info.get("abbreviation", ""),
                    "home_score": home.get("score"),
                    "away_score": away.get("score"),
                    "venue": g.get("venue", {}).get("name"),
                    "day_night": "N" if g.get("dayNight") == "night" else "D",
                    "home_starter_id": home_pitcher.get("id"),
                    "away_starter_id": away_pitcher.get("id"),
                    "doubleheader": g.get("doubleHeader", "N"),
                    "game_number": g.get("gameNumber", 1),
                    "status": g.get("status", {}).get("detailedState", ""),
                    "series_game_number": g.get("seriesGameNumber"),
                    "series_length": g.get("gamesInSeries"),
                })
        return games

    def fetch_standings(self, season: int, as_of: date | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "leagueId": "103,104",  # AL + NL
            "season": season,
        }
        if as_of:
            params["date"] = as_of.isoformat()
        raw = self._get("/standings", params=params)
        return self._parse_standings(raw, season, as_of)

    def _parse_standings(self, raw: dict, season: int,
                         as_of: date | None = None) -> list[dict[str, Any]]:
        standings = []
        as_of_date = as_of or date.today()
        for record in raw.get("records", []):
            div = record.get("division", {}).get("abbreviation", "")
            league = record.get("league", {}).get("abbreviation", "")
            for team_rec in record.get("teamRecords", []):
                gb = team_rec.get("gamesBack", "-")
                standings.append({
                    "season": season,
                    "team": team_rec.get("team", {}).get("abbreviation", ""),
                    "as_of_date": as_of_date.isoformat(),
                    "wins": team_rec.get("wins", 0),
                    "losses": team_rec.get("losses", 0),
                    "run_diff": team_rec.get("runDifferential", 0),
                    "division": div,
                    "league": league,
                    "games_back": 0.0 if gb == "-" else float(gb),
                })
        return standings

    def fetch_player_stats(self, player_id: int, season: int,
                           group: str = "hitting") -> dict[str, Any]:
        raw = self._get(f"/people/{player_id}/stats", params={
            "stats": "season", "season": season, "group": group,
        })
        splits = raw.get("stats", [{}])[0].get("splits", [])
        return splits[0].get("stat", {}) if splits else {}

    def fetch_roster(self, team_id: int, season: int) -> list[dict[str, Any]]:
        raw = self._get(f"/teams/{team_id}/roster", params={
            "season": season, "rosterType": "fullSeason",
        })
        roster = []
        for entry in raw.get("roster", []):
            person = entry.get("person", {})
            roster.append({
                "player_id": person.get("id"),
                "full_name": person.get("fullName", ""),
                "position": entry.get("position", {}).get("abbreviation", ""),
                "status": entry.get("status", {}).get("description", "Active"),
            })
        return roster
```

**Step 4: Run tests, step 5: commit**

```bash
git add src/sibyl/domains/mlb/data/ tests/unit/domains/mlb/test_fetcher.py
git commit -m "Add MLB Stats API fetcher with schedule, standings, roster endpoints"
```

---

### Task 5: Statcast Fetcher (pybaseball wrapper)

**Files:**
- Create: `src/sibyl/domains/mlb/data/statcast.py`
- Test: `tests/unit/domains/mlb/test_statcast.py`

**Step 1: Write the failing tests**

```python
# tests/unit/domains/mlb/test_statcast.py
"""Tests for Statcast data fetcher (pybaseball wrapper)."""

from unittest.mock import patch, MagicMock

import pandas as pd
import pytest

from sibyl.domains.mlb.data.statcast import StatcastFetcher


@pytest.fixture
def fetcher():
    return StatcastFetcher()


class TestStatcastFetcher:
    def test_fetch_batting_stats_with_mock(self, fetcher):
        mock_df = pd.DataFrame({
            "IDfg": [1, 2],
            "Name": ["Player A", "Player B"],
            "Team": ["NYY", "BOS"],
            "wOBA": [0.350, 0.310],
            "wRC+": [130, 105],
            "BABIP": [0.310, 0.290],
            "ISO": [0.200, 0.150],
        })
        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball") as mock_pb:
            mock_pb.return_value.batting_stats.return_value = mock_df
            result = fetcher.fetch_batting_advanced(2025)
            assert len(result) == 2
            assert "wOBA" in result.columns

    def test_fetch_pitching_stats_with_mock(self, fetcher):
        mock_df = pd.DataFrame({
            "IDfg": [1],
            "Name": ["Pitcher A"],
            "Team": ["NYY"],
            "FIP": [3.20],
            "xFIP": [3.50],
            "SIERA": [3.40],
            "WAR": [4.5],
        })
        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball") as mock_pb:
            mock_pb.return_value.pitching_stats.return_value = mock_df
            result = fetcher.fetch_pitching_advanced(2025)
            assert len(result) == 1
            assert "FIP" in result.columns

    def test_missing_pybaseball_raises(self, fetcher):
        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", side_effect=ImportError("no pybaseball")):
            with pytest.raises(ImportError):
                fetcher.fetch_batting_advanced(2025)
```

**Step 3: Write implementation**

```python
# src/sibyl/domains/mlb/data/statcast.py
"""Statcast / FanGraphs data fetcher via pybaseball.

Wraps pybaseball for advanced batting/pitching stats and Statcast metrics.
pybaseball is an optional dependency (sibyl[mlb]).
"""

from __future__ import annotations

import logging
import time
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

_MIN_REQUEST_INTERVAL = 3.0  # seconds between scraping requests


def _import_pybaseball():
    """Deferred import of pybaseball."""
    import pybaseball
    return pybaseball


class StatcastFetcher:
    """Fetches advanced stats from FanGraphs/Statcast via pybaseball."""

    def __init__(self) -> None:
        self._last_request = 0.0

    def _rate_limit(self) -> None:
        elapsed = time.time() - self._last_request
        if elapsed < _MIN_REQUEST_INTERVAL:
            time.sleep(_MIN_REQUEST_INTERVAL - elapsed)
        self._last_request = time.time()

    def fetch_batting_advanced(self, season: int) -> pd.DataFrame:
        pb = _import_pybaseball()
        self._rate_limit()
        return pb.batting_stats(season, qual=50)

    def fetch_pitching_advanced(self, season: int) -> pd.DataFrame:
        pb = _import_pybaseball()
        self._rate_limit()
        return pb.pitching_stats(season, qual=20)

    def fetch_statcast_batter(self, player_id: int, season: int) -> pd.DataFrame:
        pb = _import_pybaseball()
        self._rate_limit()
        start = f"{season}-03-01"
        end = f"{season}-11-30"
        return pb.statcast_batter(start, end, player_id)

    def fetch_statcast_pitcher(self, player_id: int, season: int) -> pd.DataFrame:
        pb = _import_pybaseball()
        self._rate_limit()
        start = f"{season}-03-01"
        end = f"{season}-11-30"
        return pb.statcast_pitcher(start, end, player_id)
```

**Step 5: Commit**

```bash
git add src/sibyl/domains/mlb/data/statcast.py tests/unit/domains/mlb/test_statcast.py
git commit -m "Add Statcast/FanGraphs data fetcher via pybaseball"
```

---

### Task 6: Ingestion Pipeline

**Files:**
- Create: `src/sibyl/domains/mlb/data/ingestion.py`
- Test: `tests/unit/domains/mlb/test_ingestion.py`

Orchestrates fetching from MLB API + pybaseball, transforms data, and inserts into PostgreSQL. Uses delete-season-then-insert pattern.

Test with mocked DB and fetcher. This task also adds `sibyl ingest mlb` CLI command.

**Commit message:** `"Add MLB data ingestion pipeline with CLI command"`

---

### Task 7: Pitching Feature Extractor

**Files:**
- Create: `src/sibyl/domains/mlb/features/__init__.py`
- Create: `src/sibyl/domains/mlb/features/pitching.py`
- Test: `tests/unit/domains/mlb/test_pitching.py`

~20 features: starter ERA, WHIP, K/9, BB/9, FIP, days_rest, bullpen ERA, bullpen usage, quality start rate, starter recent form (last 3 starts ERA/K9). All computed from `mlb_games` + `mlb_pitching_stats` DataFrames.

**Commit message:** `"Add MLB pitching feature extractor (~20 features)"`

---

### Task 8: Batting Feature Extractor

**Files:**
- Create: `src/sibyl/domains/mlb/features/batting.py`
- Test: `tests/unit/domains/mlb/test_batting.py`

~20 features: team wOBA, OPS, ISO, K%, BB%, BABIP, wRC+, lineup quality, recent form (7g/14g rolling), platoon advantage vs starter handedness.

**Commit message:** `"Add MLB batting feature extractor (~20 features)"`

---

### Task 9: Situational Feature Extractor

**Files:**
- Create: `src/sibyl/domains/mlb/features/situational.py`
- Test: `tests/unit/domains/mlb/test_situational.py`

~15 features: days_rest_starter, bullpen_usage_7d, consecutive_games, travel_distance, day_night, interleague, doubleheader, games_into_series, altitude, home_field_advantage, games_into_season, days_to_deadline, roster_expansion, home_streak, away_streak.

**Commit message:** `"Add MLB situational feature extractor (~15 features)"`

---

### Task 10: Momentum Feature Extractor

**Files:**
- Create: `src/sibyl/domains/mlb/features/momentum.py`
- Test: `tests/unit/domains/mlb/test_momentum.py`

~12 features: win_streak, run_diff_7g/14g/30g, pythagorean_wpct, pythagorean_luck, home_form_10g, away_form_10g, scoring_trend_7g, runs_allowed_trend_7g, one_run_game_pct, comeback_rate, blowout_rate.

**Commit message:** `"Add MLB momentum feature extractor (~12 features)"`

---

### Task 11: Injury + Market Feature Extractors

**Files:**
- Create: `src/sibyl/domains/mlb/features/injuries.py`
- Create: `src/sibyl/domains/mlb/features/market.py`
- Test: `tests/unit/domains/mlb/test_injuries.py`
- Test: `tests/unit/domains/mlb/test_market.py`

Injuries (~5): il_war_lost, starter_healthy, position_weighted_impact, key_player_absent, il_count.
Market (~8): opening_line, current_line, line_movement, line_movement_pct, total_movement, reverse_line_movement, consensus_pct, sharp_indicator. Market features return NaN when no odds data available.

**Commit message:** `"Add MLB injury and market feature extractors"`

---

### Task 12: Feature Extractor Orchestrator

**Files:**
- Create: `src/sibyl/domains/mlb/features/extractor.py`
- Test: `tests/unit/domains/mlb/test_extractor.py`

MLBFeatureExtractor orchestrates all 6 sub-extractors with `_safe_merge()` pattern (graceful failure per sub-extractor). Provides `feature_names()` returning the canonical ordered list of all ~80 features.

**Commit message:** `"Add MLB feature extractor orchestrator with safe_merge"`

---

### Task 13: Trainer

**Files:**
- Create: `src/sibyl/domains/mlb/trainer.py`
- Test: `tests/unit/domains/mlb/test_trainer.py`

MLBModelTrainer: query games → extract features (ThreadPoolExecutor) → create targets (home_won, home_spread, total_runs) → temporal split by season → train 3 XGBoost models → feature pruning → Platt calibration → save artifacts. Auto-registers in model registry.

Mirror NFL trainer structure: `_extract_features_batch()`, `_create_targets()`, `_temporal_split()`, `_train_three_models()`, `_tune_hyperparams()`, `_evaluate_models()`.

Test with mocked DB, mocked extractor, small synthetic dataset.

**Commit message:** `"Add MLB model trainer with temporal CV and pruning"`

---

### Task 14: Factory Wiring + CLI Commands

**Files:**
- Modify: `src/sibyl/cli/factory.py` — add `elif domain == "mlb"` branch
- Modify: `src/sibyl/cli/__init__.py` — add `sibyl train mlb` support, `sibyl ingest mlb` command
- Modify: `pyproject.toml` — add `mlb = ["pybaseball>=2.3"]` optional dep
- Modify: `src/sibyl/domains/mlb/__init__.py` — export all public symbols

**Step 3: Implementation details**

In `factory.py`, add after the economics elif:
```python
elif domain == "mlb":
    from sibyl.domains.mlb.plugin import MLBDomainPlugin
    plugin = MLBDomainPlugin(
        model_dir=domain_config.get("model_dir", ""),
        config=domain_config,
    )
```

In `__init__.py` CLI, extend train command to accept `"mlb"` domain and call `MLBModelTrainer`.

Add `ingest` command group with `mlb` subcommand.

**Commit message:** `"Wire MLB domain into factory and CLI"`

---

### Task 15: Full Test Suite Verification + Cleanup

**Files:**
- All test files in `tests/unit/domains/mlb/`
- Verify: `uv run pytest tests/ -q` — all tests pass (existing 1701 + new ~60-80)
- Verify: `uv run ruff check src/ tests/` — 0 errors

**Commit message:** `"Verify MLB domain: all tests pass, ruff clean"`

---

### Task 16: Update Documentation

**Files:**
- Modify: `CLAUDE.md` — add MLB to module map, key classes, stats
- Modify: `~/.claude/projects/-home-dro-rice-sibyl/memory/MEMORY.md` — session 32 notes

**Commit message:** `"Update docs for MLB domain (session 32)"`
