"""Tests for scripts/cleanup_models.py — Phase B4.

Covers the three retention rules independently + the orchestrator that
combines them. Real filesystem ops happen under tmp_path; a real
ModelRegistry instance is constructed against a tmp_path registry.json.

Tests do NOT exercise the git commit-back hook (that's in the systemd
unit's ExecStartPost wrapper, not in this Python module).
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.models.registry import ModelEntry, ModelRegistry


def _load_module():
    """Import scripts/cleanup_models.py without packaging it."""
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "cleanup_models", repo_root / "scripts" / "cleanup_models.py"
    )
    assert spec and spec.loader, "could not locate cleanup_models.py"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cleanup():
    return _load_module()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Fresh repo skeleton with models/ + models/_archive/."""
    (tmp_path / "models").mkdir()
    return tmp_path


@pytest.fixture
def registry(repo: Path) -> ModelRegistry:
    return ModelRegistry(path=repo / "models" / "registry.json")


def _make_entry(
    *,
    model_id: str,
    domain: str,
    status: str,
    trained_days_ago: int,
    repo: Path,
    create_dir: bool = True,
) -> ModelEntry:
    """Register an entry + create its on-disk dir."""
    trained_at = (datetime.now(UTC) - timedelta(days=trained_days_ago)).isoformat()
    rel_path = f"models/{model_id}"
    abs_path = repo / rel_path
    if create_dir:
        abs_path.mkdir(parents=True, exist_ok=True)
        (abs_path / "config.json").write_text("{}")
    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=1,
        path=rel_path,
        status=status,
        trained_at=trained_at,
        registered_at=trained_at,
        n_features=10,
    )


def _register(registry: ModelRegistry, entry: ModelEntry) -> None:
    registry.register(entry)


# ── archive_aged_deprecated ─────────────────────────────────────────


class TestArchiveAgedDeprecated:
    def test_deprecated_older_than_90d_archived(self, cleanup, repo, registry):
        e = _make_entry(
            model_id="old_dep",
            domain="crypto",
            status="deprecated",
            trained_days_ago=120,
            repo=repo,
        )
        _register(registry, e)
        now = datetime.now(UTC)

        results = cleanup.archive_aged_deprecated(repo, registry, "crypto", now=now, dry_run=False)
        assert len(results) == 1
        assert results[0]["action"] == "archive"
        # Dir moved
        assert not (repo / "models" / "old_dep").exists()
        assert (repo / "models" / "_archive" / "old_dep").exists()
        # Registry updated
        assert registry.get("old_dep").path == "models/_archive/old_dep"

    def test_deprecated_younger_than_90d_kept(self, cleanup, repo, registry):
        e = _make_entry(
            model_id="recent_dep",
            domain="crypto",
            status="deprecated",
            trained_days_ago=30,
            repo=repo,
        )
        _register(registry, e)
        results = cleanup.archive_aged_deprecated(
            repo, registry, "crypto", now=datetime.now(UTC), dry_run=False
        )
        assert results == []
        assert (repo / "models" / "recent_dep").exists()

    def test_already_archived_idempotent(self, cleanup, repo, registry):
        # Entry with path already pointing under _archive/ — script
        # should not re-archive (no double-move, no path corruption).
        archive_dir = repo / "models" / "_archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "ancient" / "config.json").parent.mkdir(parents=True)
        (archive_dir / "ancient" / "config.json").write_text("{}")
        e = ModelEntry(
            model_id="ancient",
            domain="crypto",
            version=1,
            path="models/_archive/ancient",
            status="deprecated",
            trained_at=(datetime.now(UTC) - timedelta(days=400)).isoformat(),
            registered_at=(datetime.now(UTC) - timedelta(days=400)).isoformat(),
            n_features=10,
        )
        _register(registry, e)
        results = cleanup.archive_aged_deprecated(
            repo, registry, "crypto", now=datetime.now(UTC), dry_run=False
        )
        assert results == []

    def test_dry_run_no_filesystem_change(self, cleanup, repo, registry):
        e = _make_entry(
            model_id="old_dep_dry",
            domain="crypto",
            status="deprecated",
            trained_days_ago=120,
            repo=repo,
        )
        _register(registry, e)
        results = cleanup.archive_aged_deprecated(
            repo, registry, "crypto", now=datetime.now(UTC), dry_run=True
        )
        assert len(results) == 1
        assert results[0]["dry_run"] is True
        # Dir NOT moved
        assert (repo / "models" / "old_dep_dry").exists()
        # Registry NOT updated
        assert registry.get("old_dep_dry").path == "models/old_dep_dry"


# ── delete_aged_failed ──────────────────────────────────────────────


class TestDeleteAgedFailed:
    def test_failed_older_than_30d_deleted(self, cleanup, repo, registry):
        e = _make_entry(
            model_id="ancient_fail",
            domain="crypto",
            status="failed",
            trained_days_ago=45,
            repo=repo,
        )
        _register(registry, e)
        results = cleanup.delete_aged_failed(
            repo, registry, "crypto", now=datetime.now(UTC), dry_run=False
        )
        assert len(results) == 1
        assert not (repo / "models" / "ancient_fail").exists()
        # Registry entry STILL exists (audit trail)
        assert registry.get("ancient_fail") is not None

    def test_failed_younger_than_30d_kept(self, cleanup, repo, registry):
        e = _make_entry(
            model_id="recent_fail",
            domain="crypto",
            status="failed",
            trained_days_ago=10,
            repo=repo,
        )
        _register(registry, e)
        results = cleanup.delete_aged_failed(
            repo, registry, "crypto", now=datetime.now(UTC), dry_run=False
        )
        assert results == []
        assert (repo / "models" / "recent_fail").exists()


# ── trim_experimental ───────────────────────────────────────────────


class TestTrimExperimental:
    def test_keeps_5_most_recent(self, cleanup, repo, registry):
        # Register 7 experimental crypto entries with ascending dates.
        for i in range(7):
            e = _make_entry(
                model_id=f"crypto_exp_{i}",
                domain="crypto",
                status="experimental",
                trained_days_ago=30 - i,  # older → smaller index
                repo=repo,
            )
            _register(registry, e)

        results = cleanup.trim_experimental(repo, registry, "crypto", dry_run=False)
        # 7 entries → 5 kept → 2 archived
        assert len(results) == 2
        # The 2 oldest should be archived (indices 0 and 1).
        archived_ids = {r["model_id"] for r in results}
        assert archived_ids == {"crypto_exp_0", "crypto_exp_1"}
        # The newest 5 should still be on disk
        for i in range(2, 7):
            assert (repo / "models" / f"crypto_exp_{i}").exists()
        # The 2 oldest moved to _archive
        assert (repo / "models" / "_archive" / "crypto_exp_0").exists()
        assert (repo / "models" / "_archive" / "crypto_exp_1").exists()

    def test_under_5_no_trim(self, cleanup, repo, registry):
        for i in range(3):
            _register(
                registry,
                _make_entry(
                    model_id=f"few_{i}",
                    domain="crypto",
                    status="experimental",
                    trained_days_ago=i,
                    repo=repo,
                ),
            )
        results = cleanup.trim_experimental(repo, registry, "crypto", dry_run=False)
        assert results == []

    def test_already_archived_excluded_from_count(self, cleanup, repo, registry):
        # 5 live + 3 already-archived. Should not re-trim the archived
        # ones; live count is at threshold so no archive needed.
        archive_dir = repo / "models" / "_archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            (archive_dir / f"already_{i}").mkdir()
            _register(
                registry,
                ModelEntry(
                    model_id=f"already_{i}",
                    domain="crypto",
                    version=1,
                    path=f"models/_archive/already_{i}",
                    status="experimental",
                    trained_at=(datetime.now(UTC) - timedelta(days=100)).isoformat(),
                    registered_at=(datetime.now(UTC) - timedelta(days=100)).isoformat(),
                    n_features=10,
                ),
            )
        for i in range(5):
            _register(
                registry,
                _make_entry(
                    model_id=f"live_{i}",
                    domain="crypto",
                    status="experimental",
                    trained_days_ago=i,
                    repo=repo,
                ),
            )
        results = cleanup.trim_experimental(repo, registry, "crypto", dry_run=False)
        # 5 live ≤ 5 keep_n → no trimming, archived ones ignored.
        assert results == []


# ── run_cleanup orchestrator ────────────────────────────────────────


class TestRunCleanup:
    def test_full_pipeline(self, cleanup, repo, registry):
        # Mix of statuses + ages across domains.
        _register(
            registry,
            _make_entry(
                model_id="crypto_dep_old",
                domain="crypto",
                status="deprecated",
                trained_days_ago=120,
                repo=repo,
            ),
        )
        _register(
            registry,
            _make_entry(
                model_id="crypto_fail_old",
                domain="crypto",
                status="failed",
                trained_days_ago=45,
                repo=repo,
            ),
        )
        for i in range(7):
            _register(
                registry,
                _make_entry(
                    model_id=f"crypto_exp_{i}",
                    domain="crypto",
                    status="experimental",
                    trained_days_ago=20 - i,
                    repo=repo,
                ),
            )

        summary = cleanup.run_cleanup(
            repo, registry, now=datetime.now(UTC), dry_run=False, domains=("crypto",)
        )
        assert len(summary["archived_deprecated"]) == 1
        assert len(summary["deleted_failed"]) == 1
        assert len(summary["trimmed_experimental"]) == 2

    def test_dry_run_no_changes(self, cleanup, repo, registry):
        _register(
            registry,
            _make_entry(
                model_id="crypto_dep_old",
                domain="crypto",
                status="deprecated",
                trained_days_ago=120,
                repo=repo,
            ),
        )
        summary = cleanup.run_cleanup(
            repo, registry, now=datetime.now(UTC), dry_run=True, domains=("crypto",)
        )
        assert len(summary["archived_deprecated"]) == 1
        assert summary["archived_deprecated"][0]["dry_run"] is True
        # Filesystem untouched
        assert (repo / "models" / "crypto_dep_old").exists()
        assert not (repo / "models" / "_archive").exists()


# ── policy constants ────────────────────────────────────────────────


class TestPolicyConstants:
    def test_thresholds_match_policy_doc(self, cleanup):
        # Pin to CLEANUP_POLICY.md numbers. A future policy edit
        # should update both the doc and these constants together.
        assert cleanup.EXPERIMENTAL_KEEP_N == 5
        assert cleanup.DEPRECATED_ARCHIVE_AFTER_DAYS == 90
        assert cleanup.FAILED_DELETE_AFTER_DAYS == 30

    def test_domain_list_covers_all_known(self, cleanup):
        # 7 prediction-market domains + futures + sector historic
        assert set(cleanup.DOMAINS) == {
            "crypto",
            "equities",
            "mlb",
            "nfl",
            "nhl",
            "weather",
            "economics",
            "futures",
            "sector",
        }
