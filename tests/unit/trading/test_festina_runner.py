"""Unit tests for the Festina weekly-run orchestrator (pure, no I/O)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.trading.festina import ConvictionComposite, FestinaConfig
from sibyl.trading.festina_runner import (
    FestinaRunResult,
    _hash_composite_config,
    render_briefing_md,
    run_pipeline,
)
from sibyl.trading.festina_sources.accumulation_source import AccumulationSource
from sibyl.trading.festina_sources.equities_v7_source import EquitiesV7Source

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _write_artifact(path: Path, scores: dict[str, float]) -> None:
    path.write_text(json.dumps({"as_of": NOW.isoformat(), "scores": scores}))


class TestRunPipelineInvariants:
    def test_naive_as_of_rejected(self):
        # Regression for I2: a naive as_of used to flow through to
        # FestinaRunResult.as_of and compare-fail downstream. Validated
        # fail-fast at run_pipeline entry.
        with pytest.raises(ValueError, match="as_of.*timezone-aware"):
            run_pipeline(
                sources=[],
                composite=ConvictionComposite(FestinaConfig(min_sources=1)),
                tickers=["AAPL"],
                as_of=datetime(2026, 4, 18, 12, 0, 0),  # naive
            )


class TestRunPipeline:
    def test_empty_sources_produces_empty_result(self):
        result = run_pipeline(
            sources=[],
            composite=ConvictionComposite(FestinaConfig(min_sources=1)),
            tickers=["AAPL"],
            as_of=NOW,
        )
        assert result.scores == {}
        assert result.verdicts == {}
        assert result.sources_fired == ()
        assert result.n_tickers_scored == 0

    def test_two_sources_score_intersection(self, tmp_path):
        v7_path = tmp_path / "v7.json"
        ad_path = tmp_path / "ad.json"
        _write_artifact(v7_path, {"AAPL": 2.0, "MSFT": 0.0, "XOM": -2.0})
        _write_artifact(ad_path, {"AAPL": 1.0, "MSFT": 0.5, "XOM": -1.0})

        v7 = EquitiesV7Source(v7_path)
        ad = AccumulationSource(ad_path)
        composite = ConvictionComposite(
            FestinaConfig(
                weights={"equities_v7": 0.6, "accumulation": 0.4},
                min_sources=2,
            )
        )
        result = run_pipeline(
            sources=[v7, ad],
            composite=composite,
            tickers=["AAPL", "MSFT", "XOM"],
            as_of=NOW,
        )
        assert set(result.scores) == {"AAPL", "MSFT", "XOM"}
        assert result.verdicts["AAPL"] == "HOLD"  # both sources strongly +
        assert result.verdicts["XOM"] == "EXIT"  # both sources strongly -
        assert "equities_v7" in result.sources_fired
        assert "accumulation" in result.sources_fired

    def test_sources_fired_omits_empty_sources(self, tmp_path):
        v7_path = tmp_path / "v7.json"
        ad_path = tmp_path / "ad.json"
        _write_artifact(v7_path, {"AAPL": 1.0, "MSFT": -1.0})
        _write_artifact(ad_path, {})  # empty -> source should not fire

        composite = ConvictionComposite(FestinaConfig(min_sources=1))
        result = run_pipeline(
            sources=[EquitiesV7Source(v7_path), AccumulationSource(ad_path)],
            composite=composite,
            tickers=["AAPL", "MSFT"],
            as_of=NOW,
        )
        assert result.sources_fired == ("equities_v7",)

    def test_config_hash_is_deterministic(self):
        comp = ConvictionComposite()
        h1 = _hash_composite_config(comp)
        h2 = _hash_composite_config(comp)
        assert h1 == h2

    def test_config_hash_changes_with_weights(self):
        h_default = _hash_composite_config(ConvictionComposite())
        h_custom = _hash_composite_config(
            ConvictionComposite(FestinaConfig(weights={"equities_v7": 1.0}, min_sources=1))
        )
        assert h_default != h_custom


class TestBriefingRendering:
    def _sample_result(self, tmp_path) -> FestinaRunResult:
        v7 = tmp_path / "v7.json"
        ad = tmp_path / "ad.json"
        _write_artifact(v7, {"AAPL": 2.0, "MSFT": 0.1, "XOM": -2.0})
        _write_artifact(ad, {"AAPL": 1.0, "MSFT": 0.0, "XOM": -1.0})
        return run_pipeline(
            sources=[EquitiesV7Source(v7), AccumulationSource(ad)],
            composite=ConvictionComposite(
                FestinaConfig(
                    weights={"equities_v7": 0.6, "accumulation": 0.4},
                    min_sources=2,
                )
            ),
            tickers=["AAPL", "MSFT", "XOM"],
            as_of=NOW,
        )

    def test_briefing_includes_header(self, tmp_path):
        r = self._sample_result(tmp_path)
        assert "Festina briefing" in r.briefing_md
        assert "2026-04-18" in r.briefing_md

    def test_briefing_lists_sources_fired(self, tmp_path):
        r = self._sample_result(tmp_path)
        assert "equities_v7" in r.briefing_md
        assert "accumulation" in r.briefing_md

    def test_briefing_orders_tiers_hold_first(self, tmp_path):
        r = self._sample_result(tmp_path)
        # AAPL (HOLD) should appear before XOM (EXIT) in the rendered table.
        aapl_pos = r.briefing_md.find("AAPL")
        xom_pos = r.briefing_md.find("XOM")
        assert 0 <= aapl_pos < xom_pos

    def test_briefing_empty_scores_renders_gracefully(self):
        md = render_briefing_md(as_of=NOW, scores={}, verdicts={}, sources_fired=())
        assert "No tickers" in md


class TestAccelerationPromotedSorting:
    def test_acceleration_promotion_places_ticker_in_new_tier(self, tmp_path):
        # A ticker with composite just below EXIT threshold but accel > +1
        # gets promoted to TRIM. Its sort position should be in the TRIM
        # block, not the EXIT block — important because the briefing sorts
        # by verdict first, then magnitude.
        from sibyl.trading.festina import (
            ConvictionScore,
            verdict_from_score,
        )

        # Construct ConvictionScores directly so we control composite/accel.
        now = NOW
        scores = {
            "PROMOTED": ConvictionScore(
                ticker="PROMOTED",
                composite=-0.30,  # would be EXIT statically
                by_source={},
                acceleration=1.5,  # promotes up one tier to TRIM
                missing_sources=(),
                n_sources=3,
                timestamp=now,
            ),
            "STATIC_EXIT": ConvictionScore(
                ticker="STATIC_EXIT",
                composite=-0.30,
                by_source={},
                acceleration=0.0,
                missing_sources=(),
                n_sources=3,
                timestamp=now,
            ),
        }
        verdicts = {t: verdict_from_score(s) for t, s in scores.items()}
        assert verdicts["PROMOTED"] == "TRIM"
        assert verdicts["STATIC_EXIT"] == "EXIT"

        from sibyl.trading.festina_runner import render_briefing_md

        md = render_briefing_md(as_of=now, scores=scores, verdicts=verdicts, sources_fired=())
        # PROMOTED (TRIM tier) should appear before STATIC_EXIT (EXIT tier).
        promoted_pos = md.find("PROMOTED")
        static_pos = md.find("STATIC_EXIT")
        assert 0 <= promoted_pos < static_pos


class TestUnknownTierFallback:
    def test_unknown_verdict_pushed_to_bottom_not_crashed(self):
        from sibyl.trading.festina import ConvictionScore
        from sibyl.trading.festina_runner import render_briefing_md

        score = ConvictionScore(
            ticker="X",
            composite=0.0,
            by_source={},
            acceleration=0.0,
            missing_sources=(),
            n_sources=3,
            timestamp=NOW,
        )
        md = render_briefing_md(
            as_of=NOW,
            scores={"X": score},
            verdicts={"X": "UNKNOWN_TIER"},  # future tier string
            sources_fired=(),
        )
        # Should render without raising and include the ticker.
        assert "X" in md
        assert "UNKNOWN_TIER" in md


class TestToDict:
    def test_to_dict_is_json_serializable(self, tmp_path):
        v7 = tmp_path / "v7.json"
        _write_artifact(v7, {"AAPL": 1.0, "MSFT": 0.5, "XOM": -1.0})
        result = run_pipeline(
            sources=[EquitiesV7Source(v7)],
            composite=ConvictionComposite(
                FestinaConfig(weights={"equities_v7": 1.0}, min_sources=1)
            ),
            tickers=["AAPL", "MSFT", "XOM"],
            as_of=NOW,
        )
        # Must round-trip through json.dumps without raising.
        payload = json.dumps(result.to_dict())
        restored = json.loads(payload)
        assert restored["n_tickers_scored"] == 3
        assert set(restored["scores"]) == {"AAPL", "MSFT", "XOM"}
        assert restored["config_hash"] == result.config_hash
