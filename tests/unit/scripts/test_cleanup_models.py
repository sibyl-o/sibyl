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


@pytest.fixture(autouse=True)
def _served_dirs_outside_every_test_repo(tmp_path_factory, monkeypatch):
    """The passes skip a served model_dir, read from the serving books' configs (wxfreeze
    R2). Pin those to a dir no test repo holds, so a deployed /etc/sibyl twin, readable or
    not, never changes these tests."""
    from sibyl.autopilot import retrain_freeze as rf

    book = tmp_path_factory.mktemp("books") / "paper_weather.toml"
    book.write_text('[domains.weather]\nmodel_dir = "/nonexistent/served/weather_v2"\n')
    monkeypatch.setattr(rf, "SERVING_BOOK_CONFIGS", {"weather": ((book, True),)})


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

    def test_grace_period_protects_recent_train(self, cleanup, repo, registry):
        """Operator just ran an ablation that bumps the per-domain count
        past keep_n. The new entry is < 24h old and must NOT be archived
        in this cycle — protects against the 2026-05-25 PR-2.E3 race
        where ablations were reaped within 30min of training."""
        # 5 older experimental entries (well past grace period)
        for i in range(5):
            _register(
                registry,
                _make_entry(
                    model_id=f"old_exp_{i}",
                    domain="crypto",
                    status="experimental",
                    trained_days_ago=10 + i,  # all > 24h old
                    repo=repo,
                ),
            )
        # 1 brand-new entry: 1h ago, well within grace
        _register(
            registry,
            ModelEntry(
                model_id="new_ablation",
                domain="crypto",
                version=1,
                path="models/new_ablation",
                status="experimental",
                trained_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
                registered_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
                n_features=10,
            ),
        )
        (repo / "models" / "new_ablation").mkdir(parents=True, exist_ok=True)

        results = cleanup.trim_experimental(repo, registry, "crypto", dry_run=False)
        # Total = 6, keep_n = 5. Without grace: 1 archive (the oldest).
        # With grace: still 1 archive — but the NEW entry must be the
        # one kept, not archived, even though it's not in the top-5 by
        # training date when grace doesn't apply.
        archived_ids = {r["model_id"] for r in results}
        assert "new_ablation" not in archived_ids
        # The oldest gets archived instead.
        assert "old_exp_4" in archived_ids

    def test_grace_period_keeps_protection_when_all_recent(self, cleanup, repo, registry):
        """If ALL over-cap entries are within grace, archive nothing
        this cycle — operator gets to decide which to promote first."""
        # 7 entries all trained within the last hour
        for i in range(7):
            _register(
                registry,
                ModelEntry(
                    model_id=f"recent_{i}",
                    domain="crypto",
                    version=1,
                    path=f"models/recent_{i}",
                    status="experimental",
                    trained_at=(datetime.now(UTC) - timedelta(minutes=10 * i)).isoformat(),
                    registered_at=(datetime.now(UTC) - timedelta(minutes=10 * i)).isoformat(),
                    n_features=10,
                ),
            )
            (repo / "models" / f"recent_{i}").mkdir(parents=True, exist_ok=True)

        results = cleanup.trim_experimental(repo, registry, "crypto", dry_run=False)
        # All 7 protected by grace → 0 archived, even though 7 > keep_n=5
        assert results == []

    def test_custom_grace_period_honored(self, cleanup, repo, registry):
        """Grace period is configurable so a future operator can tune
        it to their training cadence."""
        # 7 entries trained 6h ago
        for i in range(7):
            _register(
                registry,
                ModelEntry(
                    model_id=f"midage_{i}",
                    domain="crypto",
                    version=1,
                    path=f"models/midage_{i}",
                    status="experimental",
                    trained_at=(datetime.now(UTC) - timedelta(hours=6, minutes=i)).isoformat(),
                    registered_at=(datetime.now(UTC) - timedelta(hours=6, minutes=i)).isoformat(),
                    n_features=10,
                ),
            )
            (repo / "models" / f"midage_{i}").mkdir(parents=True, exist_ok=True)

        # grace=4h → 6h-old entries are PAST grace → archive 2 oldest
        results_short = cleanup.trim_experimental(
            repo, registry, "crypto", dry_run=False, grace_period_hours=4
        )
        assert len(results_short) == 2

        # Reset by re-registering (cleanup may have mutated entries)
        for i in range(7):
            _register(
                registry,
                ModelEntry(
                    model_id=f"midage2_{i}",
                    domain="crypto",
                    version=1,
                    path=f"models/midage2_{i}",
                    status="experimental",
                    trained_at=(datetime.now(UTC) - timedelta(hours=6, minutes=i)).isoformat(),
                    registered_at=(datetime.now(UTC) - timedelta(hours=6, minutes=i)).isoformat(),
                    n_features=10,
                ),
            )
            (repo / "models" / f"midage2_{i}").mkdir(parents=True, exist_ok=True)

        # grace=12h → 6h-old entries are STILL within grace → archive 0
        results_long = cleanup.trim_experimental(
            repo, registry, "crypto", dry_run=False, grace_period_hours=12
        )
        # 14 total experimental (7 from this block + 7 from prior block).
        # Of those 14, the 7 from the first block already had their dirs
        # moved/registry-mutated by the prior call. We focus on the new
        # 7 (midage2_*). The function operates on all 14 + 0 archived
        # from first block (those should still be there as experimental
        # or moved). Best assertion: no midage2_* was archived.
        archived_ids = {r["model_id"] for r in results_long}
        assert not any(mid.startswith("midage2_") for mid in archived_ids)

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


# ── the pre-registered weather family is outside the trim ──────────


def _theta_rows(
    registry: ModelRegistry,
    repo: Path,
    n: int,
    *,
    tags: list[str],
    status: str = "experimental",
    trained_days_ago: int = 4,
    prefix: str = "weather_blend_",
) -> list[str]:
    """``n`` weather θ rows shaped as ``weather_predictor.register_weather_challenger``
    writes them: experimental, an ABSOLUTE path (``--models-root <abs>``), past the grace
    period. Returns their paths."""
    paths = []
    for i in range(n):
        e = _make_entry(
            model_id=f"{prefix}{i:02d}",
            domain="weather",
            status=status,
            trained_days_ago=trained_days_ago,
            repo=repo,
        )
        e.path = str(repo / e.path)
        e.tags = list(tags)
        _register(registry, e)
        paths.append(e.path)
    return paths


class TestFamilyExemption:
    """gmk, 2026-10-01 13:58Z: ``trim_experimental`` archived 7 of the 12 θ of
    ``weather_logit_blend_v1`` (keep 5 per domain) and rewrote their registry path to a
    RELATIVE ``models/_archive/<θ>``. The family's rows are its multiple-testing record
    (``family_trial_count`` counts them, never reset) through look-1 and after."""

    def test_the_family_tag_is_the_predictors_own(self, cleanup):
        from sibyl.research import weather_predictor as wp

        assert wp.FAMILY_TAG == "weather_logit_blend_v1"
        assert wp.FAMILY_TAG in cleanup.PROTECTED_FAMILY_TAGS

    @pytest.mark.parametrize(
        "arrangement",
        ["as-registered", "family-only", "reordered", "extra-tags"],
    )
    def test_twelve_family_thetas_are_never_trimmed(self, cleanup, repo, registry, arrangement):
        from sibyl.research import weather_predictor as wp

        tags = {
            "as-registered": [wp.CHALLENGER_TAG, wp.FAMILY_TAG],
            "family-only": [wp.FAMILY_TAG],
            "reordered": [wp.FAMILY_TAG, wp.CHALLENGER_TAG],
            "extra-tags": ["dl_expert", wp.FAMILY_TAG, "x"],
        }[arrangement]
        paths = _theta_rows(registry, repo, 12, tags=tags)
        assert cleanup.trim_experimental(repo, registry, "weather", dry_run=False) == []
        rows = {e.model_id: e for e in registry.list_all(domain="weather")}
        assert sorted(e.path for e in rows.values()) == sorted(paths)
        assert all(Path(p).is_dir() for p in paths)
        assert not (repo / "models" / "_archive").exists()

    def test_control_the_same_rows_untagged_are_trimmed_to_five(self, cleanup, repo, registry):
        from sibyl.research import weather_predictor as wp

        _theta_rows(registry, repo, 12, tags=[wp.CHALLENGER_TAG])
        assert len(cleanup.trim_experimental(repo, registry, "weather", dry_run=False)) == 7

    def test_family_rows_neither_count_toward_nor_shield_the_rest(self, cleanup, repo, registry):
        """12 family θ beside 7 other weather experimental rows: the 7 are trimmed to 5 as
        if the family were not there, and the family stays where it is."""
        from sibyl.research import weather_predictor as wp

        paths = _theta_rows(registry, repo, 12, tags=[wp.CHALLENGER_TAG, wp.FAMILY_TAG])
        for i in range(7):
            _register(
                registry,
                _make_entry(
                    model_id=f"weather_other_{i}",
                    domain="weather",
                    status="experimental",
                    trained_days_ago=30 - i,
                    repo=repo,
                ),
            )
        results = cleanup.trim_experimental(repo, registry, "weather", dry_run=False)
        assert {r["model_id"] for r in results} == {"weather_other_0", "weather_other_1"}
        assert all(Path(p).is_dir() for p in paths)

    @pytest.mark.parametrize(
        ("status", "days", "action"),
        [("failed", 40, "deleted_failed"), ("deprecated", 100, "archived_deprecated")],
        ids=["failed-past-30d", "deprecated-past-90d"],
    )
    def test_no_pass_removes_a_family_row_whatever_its_status(
        self, cleanup, repo, registry, status, days, action
    ):
        """R1 W4: a θ the canary retires goes to ``deprecated`` (archived after 90 d), and
        one marked ``failed`` would be DELETED after 30 d. The family's row survives
        run_cleanup in place; the untagged CONTROL beside it is removed."""
        from sibyl.research import weather_predictor as wp

        family = _theta_rows(
            registry, repo, 1, tags=[wp.FAMILY_TAG], status=status, trained_days_ago=days
        )
        _theta_rows(
            registry,
            repo,
            1,
            tags=[wp.CHALLENGER_TAG],
            status=status,
            trained_days_ago=days,
            prefix="weather_other_",
        )
        summary = cleanup.run_cleanup(
            repo, registry, now=datetime.now(UTC), dry_run=False, domains=("weather",)
        )
        assert {r["model_id"] for r in summary[action]} == {"weather_other_00"}
        assert Path(family[0]).is_dir()
        assert registry.get("weather_blend_00").path == family[0]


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


class TestAServedModelDirIsNeverTouched:
    """wxfreeze R2: a book pins its dir in config (models/weather_v2), not the registry.
    A weather_v2 row demoted to deprecated by a manual promote, or experimental past the
    newest 5, would have moved the SERVED dir to _archive."""

    @staticmethod
    def _serve(monkeypatch, tmp_path, model_dir):
        from sibyl.autopilot import retrain_freeze as rf

        book = tmp_path / "book.toml"
        book.write_text(f'[domains.weather]\nmodel_dir = "{model_dir}"\n')
        monkeypatch.setattr(rf, "SERVING_BOOK_CONFIGS", {"weather": ((book, True),)})

    def test_a_demoted_served_row_is_not_archived(
        self, cleanup, repo, registry, monkeypatch, tmp_path
    ):
        self._serve(monkeypatch, tmp_path, repo / "models" / "weather_v2")
        for mid in ("weather_v2", "weather_v1"):
            _register(registry, _make_entry(model_id=mid, domain="weather", status="deprecated",
                                            trained_days_ago=150, repo=repo))  # fmt: skip
        out = cleanup.archive_aged_deprecated(
            repo, registry, "weather", now=datetime.now(UTC), dry_run=False
        )
        assert {r["model_id"] for r in out} == {"weather_v1"}  # CONTROL: the unserved one
        assert (repo / "models" / "weather_v2").is_dir()

    def test_an_experimental_served_row_is_never_trimmed(
        self, cleanup, repo, registry, monkeypatch, tmp_path
    ):
        self._serve(monkeypatch, tmp_path, repo / "models" / "weather_v2")
        _register(registry, _make_entry(model_id="weather_v2", domain="weather",
                                        status="experimental", trained_days_ago=60, repo=repo))  # fmt: skip
        for i in range(7):
            _register(registry, _make_entry(model_id=f"weather_x{i}", domain="weather",
                                            status="experimental", trained_days_ago=30 - i, repo=repo))  # fmt: skip
        out = cleanup.trim_experimental(repo, registry, "weather", dry_run=False)
        assert {r["model_id"] for r in out} == {"weather_x0", "weather_x1"}
        assert (repo / "models" / "weather_v2").is_dir()

    def test_an_unreadable_book_config_touches_nothing_in_its_domain(
        self, cleanup, repo, registry, monkeypatch, tmp_path
    ):
        from sibyl.autopilot import retrain_freeze as rf

        monkeypatch.setattr(
            rf, "SERVING_BOOK_CONFIGS", {"weather": ((tmp_path / "gone.toml", True),)}
        )
        for dom in ("weather", "crypto"):
            for i in range(7):
                _register(registry, _make_entry(model_id=f"{dom}_x{i}", domain=dom,
                                                status="experimental", trained_days_ago=30 - i, repo=repo))  # fmt: skip
        summary = cleanup.run_cleanup(repo, registry, now=datetime.now(UTC), dry_run=False,
                                      domains=("weather", "crypto"))  # fmt: skip
        trimmed = {r["model_id"] for r in summary["trimmed_experimental"]}
        assert trimmed == {"crypto_x0", "crypto_x1"}  # weather untouched; crypto as usual

    def test_a_row_inside_a_served_dir_is_never_touched(
        self, cleanup, repo, registry, monkeypatch, tmp_path
    ):
        """Sweep survivor: a row registered INSIDE the served dir (its Bayesian sub-dir,
        say) is protected too, not only the dir itself. CONTROL: a sibling dir is not."""
        self._serve(monkeypatch, tmp_path, repo / "models" / "weather_v2")
        for mid, rel in (
            ("wx_nested", "models/weather_v2/bayesian"),
            ("wx_sibling", "models/weather_v2b"),
        ):
            e = _make_entry(model_id=mid, domain="weather", status="deprecated", trained_days_ago=150,
                            repo=repo)  # fmt: skip
            e.path = rel
            (repo / rel).mkdir(parents=True, exist_ok=True)
            _register(registry, e)
        out = cleanup.archive_aged_deprecated(
            repo, registry, "weather", now=datetime.now(UTC), dry_run=False
        )
        assert {r["model_id"] for r in out} == {"wx_sibling"}
        assert (repo / "models" / "weather_v2" / "bayesian").is_dir()
