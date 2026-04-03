"""Tests for ResearchRegistry with PostgreSQL backend (mocked)."""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from sibyl.research.registry import (
    ResearchEntry,
    ResearchRegistry,
    _row_to_research_entry,
)


def _make_entry(
    item_id: str = "R001",
    title: str = "Test item",
    category: str = "calibration",
    status: str = "evaluating",
    priority: int = 1,
    **overrides,
) -> ResearchEntry:
    defaults = dict(
        item_id=item_id,
        title=title,
        category=category,
        status=status,
        priority=priority,
        effort="medium",
        ev_impact="moderate",
        domains=["crypto"],
        depends_on=[],
    )
    defaults.update(overrides)
    return ResearchEntry(**defaults)


def _entry_to_row(entry: ResearchEntry) -> dict:
    return {
        "item_id": entry.item_id,
        "title": entry.title,
        "category": entry.category,
        "status": entry.status,
        "priority": entry.priority,
        "effort": entry.effort,
        "ev_impact": entry.ev_impact,
        "papers": entry.papers,
        "code_targets": entry.code_targets,
        "depends_on": entry.depends_on,
        "blocks": entry.blocks,
        "new_deps": entry.new_deps,
        "domains": entry.domains,
        "notes_file": entry.notes_file,
        "proposed_at": entry.proposed_at or None,
        "evaluated_at": entry.evaluated_at,
        "implemented_at": entry.implemented_at,
        "implemented_in_session": entry.implemented_in_session,
        "benchmark": entry.benchmark,
        "updated_at": "2026-03-26T10:00:00+00:00",
    }


class TestRowToResearchEntry:
    def test_basic(self):
        entry = _make_entry()
        row = _entry_to_row(entry)
        result = _row_to_research_entry(row)
        assert result.item_id == "R001"
        assert result.category == "calibration"
        assert result.domains == ["crypto"]

    def test_string_jsonb(self):
        row = _entry_to_row(_make_entry())
        row["domains"] = '["crypto", "nfl"]'
        result = _row_to_research_entry(row)
        assert result.domains == ["crypto", "nfl"]


class TestPgRegister:
    def test_register(self, tmp_path):
        mock_db = MagicMock()
        reg = ResearchRegistry(
            registry_dir=str(tmp_path),
            backend="pg",
            db=mock_db,
        )
        entry = _make_entry()
        reg.register(entry)
        mock_db.execute.assert_called_once()
        sql = mock_db.execute.call_args[0][0]
        assert "INSERT INTO research_registry" in sql
        assert "ON CONFLICT (item_id) DO UPDATE" in sql

    def test_register_invalid_status(self, tmp_path):
        mock_db = MagicMock()
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        with pytest.raises(ValueError, match="Invalid status"):
            reg.register(_make_entry(status="bogus"))

    def test_register_invalid_category(self, tmp_path):
        mock_db = MagicMock()
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        with pytest.raises(ValueError, match="Invalid category"):
            reg.register(_make_entry(category="bogus"))


class TestPgGet:
    def test_get_found(self, tmp_path):
        mock_db = MagicMock()
        entry = _make_entry()
        mock_db.fetch_one_dict.return_value = _entry_to_row(entry)

        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        result = reg.get("R001")
        assert result is not None
        assert result.item_id == "R001"

    def test_get_not_found(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one_dict.return_value = None
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        assert reg.get("nonexistent") is None


class TestPgList:
    def test_list_all(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all_dicts.return_value = [
            _entry_to_row(_make_entry("R001")),
            _entry_to_row(_make_entry("R002")),
        ]
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        items = reg.list_items()
        assert len(items) == 2

    def test_list_by_domain(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all_dicts.return_value = []
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        reg.list_items(domain="crypto")
        sql = mock_db.fetch_all_dicts.call_args[0][0]
        assert "domains @>" in sql

    def test_list_by_status_and_category(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all_dicts.return_value = []
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        reg.list_items(status="implemented", category="ensemble")
        sql = mock_db.fetch_all_dicts.call_args[0][0]
        assert "status = %s" in sql
        assert "category = %s" in sql


class TestPgUpdateStatus:
    def test_update_status(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one.return_value = (1,)
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        reg.update_status("R001", "implemented", session=42)
        mock_db.execute.assert_called_once()
        sql = mock_db.execute.call_args[0][0]
        assert "implemented_at" in sql
        assert "implemented_in_session" in sql

    def test_update_status_not_found(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one.return_value = None
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        with pytest.raises(KeyError, match="not found"):
            reg.update_status("R999", "evaluating")

    def test_update_status_invalid(self, tmp_path):
        mock_db = MagicMock()
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        with pytest.raises(ValueError, match="Invalid status"):
            reg.update_status("R001", "bogus")


class TestPgBenchmark:
    def test_add_benchmark(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one.return_value = (1,)
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        reg.add_benchmark("R001", {"accuracy": 0.9})
        mock_db.execute.assert_called_once()

    def test_add_benchmark_not_found(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_one.return_value = None
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        with pytest.raises(KeyError, match="not found"):
            reg.add_benchmark("R999", {})


class TestPgRoadmap:
    def test_get_roadmap(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all_dicts.return_value = [
            _entry_to_row(_make_entry("R001", priority=1)),
            _entry_to_row(_make_entry("R002", priority=2)),
        ]
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        roadmap = reg.get_roadmap()
        assert 1 in roadmap
        assert 2 in roadmap


class TestPgBlockedBy:
    def test_blocked_by(self, tmp_path):
        mock_db = MagicMock()
        blocker = _make_entry("R002", depends_on=["R001"])
        mock_db.fetch_all_dicts.return_value = [_entry_to_row(blocker)]
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        blocked = reg.get_blocked_by("R001")
        assert len(blocked) == 1
        assert blocked[0].item_id == "R002"
        sql = mock_db.fetch_all_dicts.call_args[0][0]
        assert "depends_on @>" in sql


class TestPgCategories:
    def test_list_categories(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all.return_value = [("calibration",), ("ensemble",)]
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        cats = reg.list_categories()
        assert cats == ["calibration", "ensemble"]

    def test_category_stats(self, tmp_path):
        mock_db = MagicMock()
        mock_db.fetch_all.return_value = [
            ("calibration", "implemented", 3),
            ("calibration", "evaluating", 1),
            ("ensemble", "implemented", 5),
        ]
        reg = ResearchRegistry(registry_dir=str(tmp_path), backend="pg", db=mock_db)
        stats = reg.get_category_stats()
        assert stats["calibration"]["implemented"] == 3
        assert stats["ensemble"]["implemented"] == 5


class TestBackendSelection:
    def test_env_var_selects_pg(self, tmp_path):
        with patch.dict("os.environ", {"SIBYL_REGISTRY_BACKEND": "pg"}):
            mock_db = MagicMock()
            reg = ResearchRegistry(registry_dir=str(tmp_path), db=mock_db)
            assert reg._backend == "pg"

    def test_explicit_json_overrides_env(self, tmp_path):
        with patch.dict("os.environ", {"SIBYL_REGISTRY_BACKEND": "pg"}):
            reg = ResearchRegistry(registry_dir=str(tmp_path), backend="json")
            assert reg._backend == "json"
