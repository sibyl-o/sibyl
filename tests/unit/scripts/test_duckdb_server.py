"""Tests for scripts/duckdb_server.py (T3.1)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

pytest.importorskip("duckdb")
pytest.importorskip("fastapi")

# Dynamic import — scripts/ is not a package.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_SERVER_PATH = _REPO_ROOT / "scripts" / "duckdb_server.py"


@pytest.fixture
def server_module(tmp_path, monkeypatch):
    """Fresh server module with a tmp parquet data directory.

    Seeds two parquet files — one under data/crypto, one under
    data/festina — so the auto-registration path is exercised.
    """
    # Build tmp data lake.
    crypto_dir = tmp_path / "crypto"
    crypto_dir.mkdir()
    festina_dir = tmp_path / "festina"
    festina_dir.mkdir()

    pd.DataFrame({"ticker": ["BTC", "ETH"], "price": [50000.0, 3000.0]}).to_parquet(
        crypto_dir / "prices.parquet"
    )
    pd.DataFrame({"run_id": [1, 2], "composite": [0.5, 0.3]}).to_parquet(
        festina_dir / "runs.parquet"
    )

    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SIBYL_DUCKDB_PARQUET_ROOTS", raising=False)

    # Reload the module so the fixture gets a fresh connection.
    spec = importlib.util.spec_from_file_location("_duckdb_server", _SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["_duckdb_server"] = module
    spec.loader.exec_module(module)
    # Force a rebuild of the connection for this test so the new
    # SIBYL_DATA_DIR takes effect.
    module._CONN = None
    module.app = module.build_app()
    return module


@pytest.fixture
def client(server_module):
    from fastapi.testclient import TestClient

    return TestClient(server_module.app)


def test_health_returns_ok(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert isinstance(body["duckdb_version"], str)
    assert len(body["duckdb_version"]) > 0


def test_sql_select_on_registered_parquet(client):
    resp = client.post(
        "/sql",
        json={"query": "SELECT ticker, price FROM crypto_prices ORDER BY ticker"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["columns"] == ["ticker", "price"]
    assert body["n_rows"] == 2
    assert body["rows"][0] == ["BTC", 50000.0]
    assert body["rows"][1] == ["ETH", 3000.0]
    assert body["truncated"] is False
    assert isinstance(body["elapsed_ms"], (int, float))


def test_insert_update_delete_rejected(client):
    for bad in [
        "INSERT INTO crypto_prices VALUES ('XRP', 1.0)",
        "UPDATE crypto_prices SET price = 0",
        "DELETE FROM crypto_prices",
        "DROP VIEW crypto_prices",
        "CREATE TABLE foo (x INT)",
        "ATTACH '/etc/passwd' AS pw",
    ]:
        resp = client.post("/sql", json={"query": bad})
        assert resp.status_code == 400, f"expected 400 for: {bad}"
        detail = resp.json()["detail"].lower()
        assert "read-only" in detail or "allowed" in detail


def test_response_truncates_at_10k_rows(server_module, client):
    # Create a ~12k-row view via CTE so DuckDB fetches more than the cap.
    resp = client.post(
        "/sql",
        json={"query": "WITH t AS (SELECT i FROM range(12000) AS t(i)) SELECT i FROM t"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["truncated"] is True
    assert body["n_rows"] == 10_000
    assert len(body["rows"]) == 10_000


def test_invalid_sql_returns_400(client):
    resp = client.post(
        "/sql",
        json={"query": "SELECT * FROM this_view_does_not_exist_anywhere"},
    )
    assert resp.status_code == 400
    assert "detail" in resp.json()


def test_schema_endpoint_lists_registered_views(client):
    resp = client.get("/schema")
    assert resp.status_code == 200
    body = resp.json()
    assert "crypto_prices" in body["tables"]
    assert "festina_runs" in body["tables"]
    cols = {c["name"] for c in body["columns"]["crypto_prices"]}
    assert {"ticker", "price"} <= cols


def test_comment_prefix_does_not_bypass_guard(client):
    # A leading SQL comment followed by a write must still be rejected.
    resp = client.post(
        "/sql",
        json={"query": "-- harmless comment\nDELETE FROM crypto_prices"},
    )
    assert resp.status_code == 400


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
