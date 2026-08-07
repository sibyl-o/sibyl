"""Tests for :mod:`sibyl.monitoring.flywheel_velocity` + its digest section.

Ring readers are exercised against an in-memory fake ``db`` whose
``fetch_all_dicts`` returns canned rows keyed on the table named in the query
(each ring queries exactly one table). The rendering + fail-soft contracts
mirror ``test_incident_digest.py``'s fake-snapshot style: a pure-function test
per ring, a rendering test for the digest lines, and an unreadable-source test
asserting the explicit UNKNOWN rendering (never a fabricated zero).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.monitoring.flywheel_velocity import (
    RING_KEYS,
    _dispatch_ring,
    _evaluation_ring,
    _generation_ring,
    _measurement_ring,
    _meta_loop_ring,
    _promotion_ring,
    compute_flywheel_velocity,
)
from sibyl.monitoring.incident_digest import (
    DigestSnapshot,
    _flywheel_velocity_lines,
    build_digest,
    load_flywheel_velocity,
)

NOW = datetime(2026, 8, 6, 12, 0, tzinfo=UTC)


def ago(hours: float) -> datetime:
    return NOW - timedelta(hours=hours)


class FakeDB:
    """``fetch_all_dicts`` answers from a per-table map, matched on the table
    name appearing in the SQL. Any table listed in ``raise_on`` raises instead —
    the unreadable-source path each ring must degrade to an explicit error."""

    def __init__(
        self,
        tables: dict[str, list[dict[str, Any]]] | None = None,
        raise_on: tuple[str, ...] = (),
    ) -> None:
        self.tables = tables or {}
        self.raise_on = set(raise_on)
        self.queries: list[str] = []

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        self.queries.append(query)
        for name in self.raise_on:
            if name in query:
                raise RuntimeError(f"boom:{name}")
        for name, rows in self.tables.items():
            if name in query:
                return list(rows)
        return []


# --------------------------------------------------------------------------
# Ring readers
# --------------------------------------------------------------------------


class TestGenerationRing:
    def _db(self) -> FakeDB:
        return FakeDB(
            {
                "research_queue": [
                    # created 2h ago, still open
                    {
                        "kind": "AUDIT",
                        "status": "queued",
                        "created_at": ago(2),
                        "completed_at": None,
                    },
                    # created 5d ago, completed 1d ago
                    {
                        "kind": "HYPOTHESIS",
                        "status": "completed",
                        "created_at": ago(120),
                        "completed_at": ago(24),
                    },
                    # created 20d ago, still open (old backlog)
                    {
                        "kind": "AUDIT",
                        "status": "in_progress",
                        "created_at": ago(480),
                        "completed_at": None,
                    },
                    # created 40d ago (outside 30d), completed 10d ago (inside 30d)
                    {
                        "kind": "TOURNAMENT_RUN",
                        "status": "completed",
                        "created_at": ago(960),
                        "completed_at": ago(240),
                    },
                ]
            }
        )

    def test_created_and_completed_windows(self) -> None:
        out = _generation_ring(self._db(), NOW)
        assert out["created_7d"] == 2  # 2h + 5d
        assert out["created_30d"] == 3  # + 20d (40d excluded)
        assert out["completed_7d"] == 1  # 1d only
        assert out["completed_30d"] == 2  # 1d + 10d

    def test_open_backlog_age(self) -> None:
        out = _generation_ring(self._db(), NOW)
        assert out["open_count"] == 2
        assert out["open_age_oldest_h"] == 480.0
        assert out["open_age_median_h"] == 241.0  # (2 + 480) / 2

    def test_by_kind_breakdowns(self) -> None:
        out = _generation_ring(self._db(), NOW)
        assert out["created_by_kind_30d"] == {"AUDIT": 2, "HYPOTHESIS": 1}
        assert out["completed_by_kind_30d"] == {"HYPOTHESIS": 1, "TOURNAMENT_RUN": 1}

    def test_empty_is_zeros_not_error(self) -> None:
        out = _generation_ring(FakeDB({"research_queue": []}), NOW)
        assert out["created_7d"] == 0
        assert out["open_age_median_h"] is None  # no fabricated 0.0
        assert "error" not in out


class TestEvaluationRing:
    def _db(self) -> FakeDB:
        return FakeDB(
            {
                "strategy_trials": [
                    {
                        "strategy": "alpha",
                        "domain": "crypto",
                        "reason": "seed",
                        "registered_at": ago(2),
                    },
                    {
                        "strategy": "beta",
                        "domain": "nfl",
                        "reason": "seed",
                        "registered_at": ago(240),
                    },
                    {
                        "strategy": "gamma",
                        "domain": "crypto",
                        "reason": "variant",
                        "registered_at": ago(1000),
                    },
                    # quarantined: stays in the table, excluded from the count
                    {
                        "strategy": "alpha",
                        "domain": "crypto",
                        "reason": "quarantine:test",
                        "registered_at": ago(1),
                    },
                ]
            }
        )

    def test_counts_exclude_quarantined(self) -> None:
        out = _evaluation_ring(self._db(), NOW)
        assert out["n_trials_total"] == 3
        assert out["quarantined"] == 1

    def test_recency_windows_and_distinct(self) -> None:
        out = _evaluation_ring(self._db(), NOW)
        assert out["registered_7d"] == 1  # alpha 2h
        assert out["registered_30d"] == 2  # + beta 10d (gamma ~42d excluded)
        assert out["distinct_strategies"] == 3
        assert out["distinct_domains"] == 2

    def test_last_registered_ignores_quarantined(self) -> None:
        # the quarantined alpha (1h) is newer but must not set the heartbeat
        out = _evaluation_ring(self._db(), NOW)
        assert out["last_registered_age_h"] == 2.0

    def test_empty_table(self) -> None:
        out = _evaluation_ring(FakeDB({"strategy_trials": []}), NOW)
        assert out["n_trials_total"] == 0
        assert out["last_registered_age_h"] is None


class TestPromotionRing:
    def _db(self) -> FakeDB:
        return FakeDB(
            {
                "model_registry": [
                    {"status": "production", "updated_at": ago(48)},
                    {"status": "shadow_production", "updated_at": ago(240)},  # 10d, recent
                    {"status": "shadow_production", "updated_at": ago(1000)},  # ~42d, not recent
                    {"status": "paper_active", "updated_at": ago(2)},
                ]
            }
        )

    def test_pg_backend_counts(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
        out = _promotion_ring(self._db(), NOW)
        assert out["total_by_status"] == {
            "production": 1,
            "shadow_production": 2,
            "paper_active": 1,
        }
        assert out["recent_by_status_30d"] == {
            "production": 1,
            "shadow_production": 1,
            "paper_active": 1,
        }
        # headline = prod + shadow recent (paper is not a headline promotion)
        assert out["prod_shadow_updated_30d"] == 2
        assert "proxy" in out["basis"]

    def test_json_backend_is_explicit_unknown(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
        out = _promotion_ring(self._db(), NOW)
        assert "error" in out
        assert "not pg" in out["error"]

    def test_unset_backend_defaults_to_json_unknown(self, monkeypatch: Any) -> None:
        monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)
        out = _promotion_ring(self._db(), NOW)
        assert "error" in out


class TestMeasurementRing:
    def _db(self) -> FakeDB:
        # the query aggregates in SQL, so the fake returns already-grouped rows
        return FakeDB(
            {
                "model_performance_series": [
                    {"domain": "crypto", "newest_computed_at": ago(2), "points_7d": 5},
                    {"domain": "nfl", "newest_computed_at": ago(50), "points_7d": 1},
                    {"domain": "economics", "newest_computed_at": ago(400), "points_7d": 0},
                ]
            }
        )

    def test_totals_and_recent_domains(self) -> None:
        out = _measurement_ring(self._db(), NOW)
        assert out["total_points_7d"] == 6
        assert out["domains_with_recent"] == 2
        assert out["n_domains"] == 3

    def test_stalest_domain(self) -> None:
        out = _measurement_ring(self._db(), NOW)
        assert out["stalest_domain"] == "economics"
        assert out["stalest_age_h"] == 400.0

    def test_empty_series(self) -> None:
        out = _measurement_ring(FakeDB({"model_performance_series": []}), NOW)
        assert out["total_points_7d"] == 0
        assert out["stalest_domain"] is None


class TestMetaLoopRing:
    def _db(self) -> FakeDB:
        return FakeDB(
            {
                "playbooks": [
                    {
                        "status": "active",
                        "times_applied": 3,
                        "times_succeeded": 2,
                        "applications": [
                            {"ref": "a", "status": "succeeded", "at": ago(48).isoformat()},
                            {"ref": "b", "status": "failed", "at": ago(72).isoformat()},
                            {"ref": "c", "status": "pending", "at": ago(1).isoformat()},
                        ],
                    },
                    {
                        "status": "active",
                        "times_applied": 0,
                        "times_succeeded": 0,
                        "applications": [],
                    },
                    {
                        "status": "deprecated",
                        "times_applied": 5,
                        "times_succeeded": 1,
                        # resolved 83d ago — outside the 30d window
                        "applications": [
                            {"ref": "d", "status": "succeeded", "at": ago(2000).isoformat()}
                        ],
                    },
                ]
            }
        )

    def test_active_deprecated_applied(self) -> None:
        out = _meta_loop_ring(self._db(), NOW)
        assert out["active"] == 2
        assert out["deprecated"] == 1
        assert out["applied_ever"] == 2  # times_applied > 0

    def test_resolved_applications_windowed(self) -> None:
        out = _meta_loop_ring(self._db(), NOW)
        assert out["applications_succeeded_30d"] == 1  # 'a' in-window; 'd' excluded
        assert out["applications_failed_30d"] == 1  # 'b'; pending 'c' never counts


class TestDispatchRing:
    def _db(self) -> FakeDB:
        return FakeDB(
            {
                "dispatch_tasks": [
                    {"status": "queued", "created_at": ago(1), "completed_at": None},
                    {"status": "in_progress", "created_at": ago(5), "completed_at": None},
                    {"status": "completed", "created_at": ago(50), "completed_at": ago(48)},
                    {"status": "completed", "created_at": ago(30), "completed_at": ago(24)},
                    {"status": "failed", "created_at": ago(20), "completed_at": ago(10)},
                    # cancel stamps completed_at too (queue.py) — must be counted,
                    # not fall through both terminal branches uncounted
                    {"status": "cancelled", "created_at": ago(15), "completed_at": ago(12)},
                    # completed 12.5d ago — outside the 7d window
                    {"status": "completed", "created_at": ago(400), "completed_at": ago(300)},
                ]
            }
        )

    def test_open_and_terminal_counts(self) -> None:
        out = _dispatch_ring(self._db(), NOW)
        assert out["queued"] == 1
        assert out["claimed"] == 1
        assert out["completed_7d"] == 2  # 48h + 24h (300h excluded)
        assert out["failed_7d"] == 1
        assert out["cancelled_7d"] == 1  # in-window terminal, not silently dropped

    def test_completion_median(self) -> None:
        out = _dispatch_ring(self._db(), NOW)
        assert out["completion_median_h"] == 4.0  # median(2.0, 6.0)


# --------------------------------------------------------------------------
# compute_flywheel_velocity (public) + fail-soft
# --------------------------------------------------------------------------


class TestCompute:
    def test_returns_all_six_rings(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
        out = compute_flywheel_velocity(FakeDB(), NOW)
        assert set(out) == set(RING_KEYS)
        assert len(RING_KEYS) == 6

    def test_broken_db_degrades_every_ring_to_error(self, monkeypatch: Any) -> None:
        # a db that raises on EVERY table must yield six explicit errors, never
        # a crash and never a fabricated healthy zero.
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
        db = FakeDB(
            raise_on=(
                "research_queue",
                "strategy_trials",
                "model_registry",
                "model_performance_series",
                "playbooks",
                "dispatch_tasks",
            )
        )
        out = compute_flywheel_velocity(db, NOW)
        assert set(out) == set(RING_KEYS)
        for key in RING_KEYS:
            assert "error" in out[key], key

    def test_one_unreadable_ring_does_not_sink_others(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
        db = FakeDB(
            tables={
                "strategy_trials": [
                    {"strategy": "x", "domain": "crypto", "reason": "seed", "registered_at": ago(1)}
                ]
            },
            raise_on=("research_queue",),
        )
        out = compute_flywheel_velocity(db, NOW)
        assert "error" in out["generation"]
        assert "error" not in out["evaluation"]
        assert out["evaluation"]["n_trials_total"] == 1


# --------------------------------------------------------------------------
# Digest rendering
# --------------------------------------------------------------------------


def _healthy_velocity() -> dict[str, Any]:
    return {
        "generation": {
            "created_7d": 4,
            "completed_7d": 3,
            "created_30d": 12,
            "completed_30d": 9,
            "open_count": 5,
            "open_age_oldest_h": 200.0,
            "open_age_median_h": 40.0,
        },
        "evaluation": {
            "registered_7d": 2,
            "registered_30d": 6,
            "n_trials_total": 44,
            "distinct_domains": 3,
            "last_registered_age_h": 12.0,
        },
        "promotion": {
            "prod_shadow_updated_30d": 1,
            "recent_by_status_30d": {"shadow_production": 1},
            "total_by_status": {"production": 7, "shadow_production": 1, "paper_active": 2},
            "basis": "updated_at proxy (no transition log)",
        },
        "measurement": {
            "total_points_7d": 21,
            "domains_with_recent": 4,
            "n_domains": 7,
            "stalest_domain": "economics",
            "stalest_age_h": 300.0,
        },
        "meta_loop": {
            "active": 9,
            "deprecated": 2,
            "applied_ever": 5,
            "applications_succeeded_30d": 3,
            "applications_failed_30d": 1,
        },
        "dispatch": {
            "completed_7d": 8,
            "failed_7d": 1,
            "cancelled_7d": 2,
            "queued": 2,
            "claimed": 1,
            "completion_median_h": 3.5,
        },
    }


class TestRenderer:
    def test_all_six_lines_present_with_raw_counts(self) -> None:
        s = "\n".join(_flywheel_velocity_lines(_healthy_velocity()))
        assert "Generation (research_queue): 4 created / 3 completed 7d (12/9 30d)" in s
        assert "5 open, oldest 200.0h, median 40.0h" in s
        assert (
            "Evaluation (strategy_trials): 2 trial(s)/7d, 6/30d — 44 total across 3 domain(s)" in s
        )
        assert "last 12.0h ago" in s
        assert "Promotion (model_registry): 1 prod/shadow updated 30d [proxy]" in s
        assert "totals prod 7, shadow 1, paper 2" in s
        assert "Measurement (model_performance_series): 21 point(s)/7d across 4/7 domain(s)" in s
        assert "stalest economics 300.0h" in s
        assert (
            "Meta-loop (playbooks): 9 active / 2 deprecated, 5 ever-applied; resolved 3✓/1✗ 30d"
            in s
        )
        assert (
            "Dispatch (dispatch_tasks): 8✓/1✗/2 cancelled 7d, 2 queued / 1 active; median 3.5h" in s
        )

    def test_none_ages_render_na_not_zero(self) -> None:
        vel = _healthy_velocity()
        vel["generation"]["open_age_median_h"] = None
        vel["generation"]["open_age_oldest_h"] = None
        vel["dispatch"]["completion_median_h"] = None
        s = "\n".join(_flywheel_velocity_lines(vel))
        assert "oldest n/a, median n/a" in s
        assert "median n/a" in s  # dispatch

    def test_errored_ring_renders_unknown_never_a_number(self) -> None:
        vel = _healthy_velocity()
        vel["promotion"] = {"error": "registry backend=json (not pg) — promotions not PG-tracked"}
        lines = _flywheel_velocity_lines(vel)
        promo = next(line for line in lines if line.startswith("• Promotion"))
        assert "UNKNOWN" in promo
        assert "not pg" in promo
        assert "updated 30d" not in promo  # no fabricated healthy headline

    def test_error_text_is_mrkdwn_escaped_and_redacted(self) -> None:
        vel = _healthy_velocity()
        vel["dispatch"] = {"error": "a & <!channel> TOKEN=" + "x" * 45}
        s = "\n".join(_flywheel_velocity_lines(vel))
        assert "&amp;" in s
        assert "<!channel>" not in s
        assert "TOKEN=" not in s  # redacted

    def test_missing_ring_is_unknown(self) -> None:
        lines = _flywheel_velocity_lines({})  # nothing populated
        assert len(lines) == 6
        for line in lines:
            assert "UNKNOWN" in line


class TestDigestIntegration:
    def _snap(self, **kw: Any) -> DigestSnapshot:
        base: dict[str, Any] = dict(
            as_of=NOW,
            open_by_severity={"critical": 1},
            top_open=[],
            opened_24h=1,
            escalated_24h=0,
            mutes_expiring=[],
        )
        base.update(kw)
        return DigestSnapshot(**base)

    def test_section_absent_when_velocity_none(self) -> None:
        out = build_digest(self._snap())
        assert out is not None
        _, blocks = out
        assert "Flywheel velocity" not in str(blocks)

    def test_section_appended_when_populated(self) -> None:
        out = build_digest(self._snap(flywheel_velocity=_healthy_velocity()))
        assert out is not None
        _, blocks = out
        section = blocks[-1]["text"]["text"]
        assert "Flywheel velocity" in section
        assert "Generation (research_queue)" in section

    def test_flywheel_comes_after_release_clocks(self) -> None:
        out = build_digest(self._snap(release_clocks={}, flywheel_velocity=_healthy_velocity()))
        assert out is not None
        _, blocks = out
        assert len(blocks) == 4
        assert "Release clocks" in blocks[2]["text"]["text"]
        assert "Flywheel velocity" in blocks[3]["text"]["text"]

    def test_velocity_alone_does_not_defeat_empty_day_suppression(self) -> None:
        # by design: suppression is unchanged. The real driver also populates
        # release_clocks, which is what defeats suppression.
        snap = self._snap(
            open_by_severity={},
            top_open=[],
            opened_24h=0,
            escalated_24h=0,
            mutes_expiring=[],
            flywheel_velocity=_healthy_velocity(),
        )
        assert build_digest(snap) is None


class TestLoaderFailSoft:
    def test_load_never_raises_and_returns_all_rings(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
        db = FakeDB(
            raise_on=(
                "research_queue",
                "strategy_trials",
                "model_registry",
                "model_performance_series",
                "playbooks",
                "dispatch_tasks",
            )
        )
        out = load_flywheel_velocity(NOW, db=db)
        assert set(out) == set(RING_KEYS)
        for key in RING_KEYS:
            assert "error" in out[key]
