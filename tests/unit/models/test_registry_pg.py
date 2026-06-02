"""Tests for ModelRegistry with PostgreSQL backend (mocked)."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from sibyl.models.registry import ModelEntry, ModelRegistry, _row_to_entry


def _make_entry(
    model_id: str = "crypto_v5",
    domain: str = "crypto",
    version: int = 5,
    status: str = "experimental",
    **overrides,
) -> ModelEntry:
    defaults = dict(
        model_id=model_id,
        domain=domain,
        version=version,
        path=f"models/{model_id}",
        status=status,
        trained_at="2026-02-19T13:00:00+00:00",
        registered_at="2026-02-19T14:00:00+00:00",
        n_features=33,
        features=["feat_a", "feat_b"],
        metrics={"accuracy": 0.808, "auc": 0.892},
    )
    defaults.update(overrides)
    return ModelEntry(**defaults)


def _entry_to_row(entry: ModelEntry) -> dict:
    """Simulate a PG row dict from an entry."""
    return {
        "model_id": entry.model_id,
        "domain": entry.domain,
        "version": entry.version,
        "path": entry.path,
        "status": entry.status,
        "trained_at": entry.trained_at,
        "registered_at": entry.registered_at,
        "n_features": entry.n_features,
        "features": entry.features,  # psycopg2 auto-parses JSONB
        "n_features_original": entry.n_features_original,
        "assets": entry.assets,
        "val_year": entry.val_year,
        "n_train": entry.n_train,
        "n_val": entry.n_val,
        "metrics": entry.metrics,
        "platt": entry.platt,
        "feature_importance": entry.feature_importance,
        "hyperparams": entry.hyperparams,
        "model_size_bytes": entry.model_size_bytes,
        "description": entry.description,
        "parent_version": entry.parent_version,
        "tags": entry.tags,  # psycopg2 auto-parses JSONB
        "updated_at": "2026-02-19T15:00:00+00:00",
    }


class TestPgTags:
    """ADR-011 Phase 1: tags must persist through the pg backend (not dropped)."""

    def test_register_writes_tags(self, tmp_path):
        mock_db = MagicMock()
        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        reg.register(_make_entry(model_id="crypto_tft_v17", tags=["dl_expert", "shadow"]))
        sql, params = mock_db.execute.call_args[0]
        assert "tags" in sql, "UPSERT must include the tags column"
        assert '"dl_expert"' in "".join(str(p) for p in params), (
            "tags value must be in the upsert params"
        )

    def test_get_reads_tags(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one_dict.return_value = _entry_to_row(_make_entry(tags=["dl_expert"]))
        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        entry = reg.get("crypto_v5")
        assert entry is not None
        assert "dl_expert" in entry.tags


class TestRowToEntry:
    def test_basic_conversion(self):
        entry = _make_entry()
        row = _entry_to_row(entry)
        result = _row_to_entry(row)
        assert result.model_id == "crypto_v5"
        assert result.domain == "crypto"
        assert result.metrics == {"accuracy": 0.808, "auc": 0.892}
        assert result.features == ["feat_a", "feat_b"]

    def test_none_jsonb_fields(self):
        row = _entry_to_row(_make_entry())
        row["platt"] = None
        row["feature_importance"] = None
        row["hyperparams"] = None
        result = _row_to_entry(row)
        assert result.platt is None
        assert result.feature_importance is None
        assert result.hyperparams is None

    def test_string_jsonb_fields(self):
        row = _entry_to_row(_make_entry())
        row["features"] = '["a", "b"]'
        row["metrics"] = '{"acc": 0.9}'
        result = _row_to_entry(row)
        assert result.features == ["a", "b"]
        assert result.metrics == {"acc": 0.9}


class TestPgRegister:
    def test_register_calls_upsert(self, tmp_path):
        mock_db = MagicMock()
        reg = ModelRegistry(
            path=tmp_path / "unused.json",
            backend="pg",
            db=mock_db,
        )
        entry = _make_entry()
        reg.register(entry)
        mock_db.execute.assert_called_once()
        sql = mock_db.execute.call_args[0][0]
        assert "INSERT INTO model_registry" in sql
        assert "ON CONFLICT (model_id) DO UPDATE" in sql

    def test_register_invalid_status_raises(self, tmp_path):
        mock_db = MagicMock()
        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        with pytest.raises(ValueError, match="Invalid status"):
            reg.register(_make_entry(status="bogus"))
        mock_db.execute.assert_not_called()


class TestPgGet:
    def test_get_found(self, tmp_path):
        mock_db = MagicMock()
        entry = _make_entry()
        mock_db.fetch_one_dict.return_value = _entry_to_row(entry)

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        result = reg.get("crypto_v5")
        assert result is not None
        assert result.model_id == "crypto_v5"
        mock_db.fetch_one_dict.assert_called_once()

    def test_get_not_found(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one_dict.return_value = None

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        assert reg.get("nonexistent") is None


class TestPgList:
    def test_list_all(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all_dicts.return_value = [
            _entry_to_row(_make_entry("crypto_v3", version=3)),
            _entry_to_row(_make_entry("crypto_v5", version=5)),
        ]

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        entries = reg.list_all()
        assert len(entries) == 2
        sql = mock_db.fetch_all_dicts.call_args[0][0]
        assert "ORDER BY domain, version" in sql

    def test_list_by_domain(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all_dicts.return_value = [
            _entry_to_row(_make_entry("crypto_v5")),
        ]

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        entries = reg.list_all(domain="crypto")
        assert len(entries) == 1
        sql = mock_db.fetch_all_dicts.call_args[0][0]
        assert "domain = %s" in sql

    def test_list_by_domain_and_status(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all_dicts.return_value = []

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        reg.list_all(domain="nfl", status="production")
        sql = mock_db.fetch_all_dicts.call_args[0][0]
        assert "domain = %s" in sql
        assert "status = %s" in sql


class TestPgPromote:
    def test_promote_to_production(self, tmp_path):
        mock_db = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = ("crypto",)
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_db.transaction.return_value.__enter__ = lambda s: mock_conn
        mock_db.transaction.return_value.__exit__ = MagicMock(return_value=False)

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        reg.promote("crypto_v5", "production")

        # Should have: SELECT domain, UPDATE demote, UPDATE promote
        assert mock_cursor.execute.call_count == 3
        calls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert "SELECT domain" in calls[0]
        assert "deprecated" in calls[1]  # demote
        assert "UPDATE model_registry SET status" in calls[2]  # promote

    def test_promote_missing_raises(self, tmp_path):
        mock_db = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_db.transaction.return_value.__enter__ = lambda s: mock_conn
        mock_db.transaction.return_value.__exit__ = MagicMock(return_value=False)

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        with pytest.raises(KeyError, match="not found"):
            reg.promote("nonexistent")

    def test_promote_to_staging_no_demote(self, tmp_path):
        mock_db = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = ("crypto",)
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_db.transaction.return_value.__enter__ = lambda s: mock_conn
        mock_db.transaction.return_value.__exit__ = MagicMock(return_value=False)

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        reg.promote("crypto_v5", "staging")

        # Should have: SELECT domain, UPDATE promote (no demote step)
        assert mock_cursor.execute.call_count == 2

    def test_promote_invalid_status_raises(self, tmp_path):
        mock_db = MagicMock()
        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        with pytest.raises(ValueError, match="Invalid status"):
            reg.promote("crypto_v5", "invalid")


class TestPgDeprecate:
    def test_deprecate(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one.return_value = (1,)

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        reg.deprecate("crypto_v5")
        mock_db.execute.assert_called_once()
        assert "deprecated" in mock_db.execute.call_args[0][1]

    def test_deprecate_missing_raises(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one.return_value = None

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        with pytest.raises(KeyError, match="not found"):
            reg.deprecate("nonexistent")


class TestPgGetProduction:
    def test_get_production(self, tmp_path):
        mock_db = MagicMock()
        entry = _make_entry(status="production")
        mock_db.fetch_one_dict.return_value = _entry_to_row(entry)

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        result = reg.get_production("crypto")
        assert result is not None
        assert result.status == "production"

    def test_get_production_none(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one_dict.return_value = None

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        assert reg.get_production("crypto") is None


class TestPgCompare:
    def test_compare_uses_get(self, tmp_path):
        mock_db = MagicMock()
        entry1 = _make_entry("crypto_v3", version=3, metrics={"accuracy": 0.79})
        entry2 = _make_entry("crypto_v5", version=5, metrics={"accuracy": 0.81})
        mock_db.fetch_one_dict.side_effect = [
            _entry_to_row(entry1),
            _entry_to_row(entry2),
        ]

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        result = reg.compare("crypto_v3", "crypto_v5")
        assert result["crypto_v3"]["accuracy"] == 0.79
        assert result["crypto_v5"]["accuracy"] == 0.81


class TestBackendSelection:
    def test_env_var_selects_backend(self, tmp_path):
        with patch.dict("os.environ", {"SIBYL_REGISTRY_BACKEND": "pg"}):
            mock_db = MagicMock()
            reg = ModelRegistry(path=tmp_path / "x.json", db=mock_db)
            assert reg._backend == "pg"

    def test_explicit_backend_overrides_env(self, tmp_path):
        with patch.dict("os.environ", {"SIBYL_REGISTRY_BACKEND": "pg"}):
            reg = ModelRegistry(path=tmp_path / "x.json", backend="json")
            assert reg._backend == "json"

    def test_default_is_json(self, tmp_path):
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("SIBYL_REGISTRY_BACKEND", None)
            reg = ModelRegistry(path=tmp_path / "x.json")
            assert reg._backend == "json"
