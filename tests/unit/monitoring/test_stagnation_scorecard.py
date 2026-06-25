"""Unit tests for StagnationScorecard.

Uses fakes (not mocks) for ModelRegistry and LessonsStore so the test
suite never touches PG. The scoring formula is deterministic; tests pin
the exact thresholds + component weights.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.monitoring.stagnation_scorecard import (
    DEFAULT_DOMAINS,
    DomainStagnationReport,
    StagnationScorecard,
)

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


@dataclass
class _FakeModelEntry:
    model_id: str
    domain: str
    version: int
    trained_at: str
    n_features: int = 100
    status: str = "production"
    tags: list[str] = field(default_factory=list)


class _FakeRegistry:
    def __init__(self, by_domain: dict[str, _FakeModelEntry] | None = None) -> None:
        self._by_domain = by_domain or {}

    def get_production(self, domain: str) -> _FakeModelEntry | None:
        return self._by_domain.get(domain)


@dataclass
class _FakeLesson:
    kind: str
    domain: str | None


class _FakeLessons:
    def __init__(self, lessons: list[_FakeLesson] | None = None) -> None:
        self._lessons = lessons or []
        self.fail = False

    def list_recent(
        self,
        *,
        kinds: list[str] | None = None,
        sources: list[str] | None = None,
        domain: str | None = None,
        days: int = 7,
        limit: int = 200,
        include_superseded: bool = False,
    ) -> list[_FakeLesson]:
        if self.fail:
            raise RuntimeError("simulated lessons outage")
        return [
            lesson
            for lesson in self._lessons
            if (kinds is None or lesson.kind in kinds)
            and (domain is None or lesson.domain == domain)
        ][:limit]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

NOW = datetime(2026, 4, 30, 12, 0, tzinfo=UTC)


def _entry_aged(
    domain: str,
    days: int,
    version: int = 1,
    *,
    tags: list[str] | None = None,
) -> _FakeModelEntry:
    trained = (NOW - timedelta(days=days)).isoformat()
    return _FakeModelEntry(
        model_id=f"{domain}_v{version}",
        domain=domain,
        version=version,
        trained_at=trained,
        tags=tags or [],
    )


def _make(
    *,
    registry: dict[str, _FakeModelEntry] | None = None,
    lessons: list[_FakeLesson] | None = None,
    domains: tuple[str, ...] = DEFAULT_DOMAINS,
) -> StagnationScorecard:
    return StagnationScorecard(
        registry=_FakeRegistry(registry),
        lessons=_FakeLessons(lessons),
        domains=domains,
        now=NOW,
    )


# ---------------------------------------------------------------------------
# Default domains constant
# ---------------------------------------------------------------------------


class TestDefaultDomains:
    def test_seven_domains(self) -> None:
        assert len(DEFAULT_DOMAINS) == 7

    def test_includes_each_plugin_domain(self) -> None:
        for d in ("equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics"):
            assert d in DEFAULT_DOMAINS


# ---------------------------------------------------------------------------
# Score components
# ---------------------------------------------------------------------------


class TestModelAgeComponent:
    # Uses a NON-frozen domain (crypto) so the live age formula is exercised.
    # The frozen-model age exemption (equities) is covered separately in
    # TestFrozenModelAgeExemption.
    def test_no_production_model_maxes_age_component(self) -> None:
        scorer = _make(registry={})
        report = scorer.score_domain("crypto")
        assert report.has_production_model is False
        assert report.model_age_component == 1.0
        assert report.model_age_days is None

    def test_fresh_model_has_low_age_component(self) -> None:
        scorer = _make(registry={"crypto": _entry_aged("crypto", 9)})
        report = scorer.score_domain("crypto")
        assert report.model_age_days == 9
        assert report.model_age_component == pytest.approx(0.1)

    def test_45_day_model_is_half_aged(self) -> None:
        scorer = _make(registry={"crypto": _entry_aged("crypto", 45)})
        report = scorer.score_domain("crypto")
        assert report.model_age_component == pytest.approx(0.5)

    def test_old_model_caps_at_one(self) -> None:
        scorer = _make(registry={"crypto": _entry_aged("crypto", 365)})
        report = scorer.score_domain("crypto")
        assert report.model_age_component == 1.0


class TestPromotionDroughtComponent:
    def test_zero_promotions_is_full_drought(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 9)},
            lessons=[],
        )
        report = scorer.score_domain("equities")
        assert report.n_auto_promotions_7d == 0
        assert report.promotion_drought_component == 1.0

    def test_any_promotion_zeroes_drought(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 9)},
            lessons=[_FakeLesson(kind="auto_promotion", domain="equities")],
        )
        report = scorer.score_domain("equities")
        assert report.n_auto_promotions_7d == 1
        assert report.promotion_drought_component == 0.0

    def test_promotion_in_other_domain_does_not_clear_drought(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 9)},
            lessons=[_FakeLesson(kind="auto_promotion", domain="crypto")],
        )
        report = scorer.score_domain("equities")
        assert report.n_auto_promotions_7d == 0
        assert report.promotion_drought_component == 1.0


class TestAnomalyDensityComponent:
    def test_zero_anomalies_is_zero_density(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 9)},
            lessons=[],
        )
        report = scorer.score_domain("equities")
        assert report.anomaly_density_component == 0.0

    def test_five_anomalies_is_half_density(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 9)},
            lessons=[_FakeLesson(kind="anomaly", domain="equities") for _ in range(5)],
        )
        report = scorer.score_domain("equities")
        assert report.n_anomalies_7d == 5
        assert report.anomaly_density_component == pytest.approx(0.5)

    def test_density_caps_at_one(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 9)},
            lessons=[_FakeLesson(kind="anomaly", domain="equities") for _ in range(50)],
        )
        report = scorer.score_domain("equities")
        assert report.anomaly_density_component == 1.0


# ---------------------------------------------------------------------------
# Composite score + severity bands
# ---------------------------------------------------------------------------


class TestCompositeScore:
    def test_fresh_model_with_promotion_is_green(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 5)},
            lessons=[_FakeLesson(kind="auto_promotion", domain="equities")],
        )
        report = scorer.score_domain("equities")
        # 0.4 * (5/90) + 0.4 * 0 + 0.2 * 0 ≈ 0.022
        assert report.stagnation_score < 0.10
        assert report.severity == "green"

    def test_no_model_no_promotion_no_anomaly_is_red(self) -> None:
        # Non-frozen domain so the age component is live.
        scorer = _make(registry={}, lessons=[])
        report = scorer.score_domain("crypto")
        # 0.4 * 1 + 0.4 * 1 + 0.2 * 0 = 0.80
        assert report.stagnation_score == pytest.approx(0.80)
        assert report.severity == "red"

    def test_aging_model_no_promotion_yellow_to_red_band(self) -> None:
        scorer = _make(
            registry={"crypto": _entry_aged("crypto", 60)},
            lessons=[],
        )
        report = scorer.score_domain("crypto")
        # 0.4 * (60/90) + 0.4 * 1 + 0.2 * 0 = 0.267 + 0.4 = 0.667
        assert report.stagnation_score == pytest.approx(0.6667, abs=1e-3)
        assert report.severity == "yellow"

    def test_old_model_no_activity_high_anomalies_pegs_red(self) -> None:
        scorer = _make(
            registry={"crypto": _entry_aged("crypto", 90)},
            lessons=[_FakeLesson(kind="anomaly", domain="crypto") for _ in range(10)],
        )
        report = scorer.score_domain("crypto")
        # 0.4 * 1 + 0.4 * 1 + 0.2 * 1 = 1.0
        assert report.stagnation_score == 1.0
        assert report.severity == "red"

    def test_components_sum_to_score(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 30)},
            lessons=[_FakeLesson(kind="anomaly", domain="equities") for _ in range(3)],
        )
        report = scorer.score_domain("equities")
        expected = (
            0.40 * report.model_age_component
            + 0.40 * report.promotion_drought_component
            + 0.20 * report.anomaly_density_component
        )
        assert report.stagnation_score == pytest.approx(expected, abs=1e-3)


# ---------------------------------------------------------------------------
# score_all + serialization + outage handling
# ---------------------------------------------------------------------------


class TestScoreAll:
    def test_score_all_returns_one_per_domain_in_order(self) -> None:
        scorer = _make()
        reports = scorer.score_all()
        assert len(reports) == len(DEFAULT_DOMAINS)
        assert [r.domain for r in reports] == list(DEFAULT_DOMAINS)

    def test_score_all_with_custom_domain_subset(self) -> None:
        scorer = _make(domains=("nhl", "crypto"))
        reports = scorer.score_all()
        assert [r.domain for r in reports] == ["nhl", "crypto"]


class TestSerialization:
    def test_to_dict_shape(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 30, version=7)},
            lessons=[
                _FakeLesson(kind="auto_promotion", domain="equities"),
                _FakeLesson(kind="anomaly", domain="equities"),
            ],
        )
        report = scorer.score_domain("equities")
        d = scorer.to_dict(report)
        assert d["domain"] == "equities"
        assert d["model_id"] == "equities_v7"
        assert d["model_version"] == 7
        assert d["n_anomalies_7d"] == 1
        assert d["n_auto_promotions_7d"] == 1
        assert "components" in d
        assert "stagnation_score" in d
        assert d["severity"] in ("green", "yellow", "red")


class TestLessonsOutage:
    def test_falls_back_to_zero_counts_on_lessons_failure(self) -> None:
        registry = _FakeRegistry({"equities": _entry_aged("equities", 30)})
        lessons = _FakeLessons([])
        lessons.fail = True
        scorer = StagnationScorecard(
            registry=registry,
            lessons=lessons,
            domains=("equities",),
            now=NOW,
        )
        report = scorer.score_domain("equities")
        assert report.n_anomalies_7d == 0
        assert report.n_auto_promotions_7d == 0
        # promotion_drought goes high (no promotion seen) but the rest works.
        assert report.promotion_drought_component == 1.0


class TestContributors:
    def test_old_model_no_promotion_lists_both(self) -> None:
        # Non-frozen domain so the model_old contributor is emitted.
        scorer = _make(registry={"crypto": _entry_aged("crypto", 100)}, lessons=[])
        report = scorer.score_domain("crypto")
        assert "model_old" in report.contributors
        assert "no_promotions_7d" in report.contributors

    def test_fresh_model_with_promotion_has_no_contributors(self) -> None:
        scorer = _make(
            registry={"equities": _entry_aged("equities", 5)},
            lessons=[_FakeLesson(kind="auto_promotion", domain="equities")],
        )
        report = scorer.score_domain("equities")
        assert report.contributors == []


# ---------------------------------------------------------------------------
# DomainStagnationReport dataclass shape
# ---------------------------------------------------------------------------


class TestDomainStagnationReport:
    def test_is_frozen(self) -> None:
        scorer = _make(registry={"equities": _entry_aged("equities", 9)})
        report = scorer.score_domain("equities")
        assert isinstance(report, DomainStagnationReport)
        with pytest.raises(Exception):
            report.severity = "red"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Frozen-model age exemption (W4-3a)
# ---------------------------------------------------------------------------


class TestFrozenModelAgeExemption:
    """A deliberately-frozen canonical model (e.g. equities v7) must not
    alarm on model-age staleness. ONLY the age component is exempt —
    promotion_drought and anomaly_density still bite."""

    def test_frozen_allowlist_domain_zeroes_age_component(self) -> None:
        # equities is on the allow-list — an ancient model must not age-alarm.
        scorer = _make(registry={"equities": _entry_aged("equities", 365)})
        report = scorer.score_domain("equities")
        assert report.model_age_days == 365
        assert report.model_age_component == 0.0
        # ...and the model_old contributor is suppressed.
        assert "model_old" not in report.contributors
        assert "model_aging" not in report.contributors

    def test_non_frozen_domain_at_same_age_still_trips_model_old(self) -> None:
        # crypto is NOT on the allow-list and carries no frozen tag — the
        # same old age must still raise the age alarm + model_old contributor.
        scorer = _make(registry={"crypto": _entry_aged("crypto", 365)})
        report = scorer.score_domain("crypto")
        assert report.model_age_days == 365
        assert report.model_age_component == 1.0
        assert "model_old" in report.contributors

    def test_frozen_via_tag_zeroes_age_component(self) -> None:
        # A non-allow-list domain carrying a 'frozen' registry tag is exempt
        # too (future-proofs the tag path alongside the allow-list).
        scorer = _make(registry={"crypto": _entry_aged("crypto", 365, tags=["frozen"])})
        report = scorer.score_domain("crypto")
        assert report.model_age_component == 0.0
        assert "model_old" not in report.contributors

    def test_canonical_tag_also_exempts(self) -> None:
        scorer = _make(registry={"crypto": _entry_aged("crypto", 365, tags=["canonical"])})
        report = scorer.score_domain("crypto")
        assert report.model_age_component == 0.0

    def test_frozen_exemption_leaves_promotion_drought_untouched(self) -> None:
        # Frozen exempts ONLY age. Zero promotions still drives drought to 1.0.
        scorer = _make(
            registry={"equities": _entry_aged("equities", 365)},
            lessons=[],
        )
        report = scorer.score_domain("equities")
        assert report.model_age_component == 0.0
        assert report.promotion_drought_component == 1.0
        assert "no_promotions_7d" in report.contributors
        # score = 0.4*0 + 0.4*1 + 0.2*0 = 0.40 (drought still bites).
        assert report.stagnation_score == pytest.approx(0.40)
