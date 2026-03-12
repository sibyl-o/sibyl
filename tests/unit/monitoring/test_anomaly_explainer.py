"""Tests for AnomalyExplainer — template and LLM-based anomaly explanations."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from unittest.mock import MagicMock, patch

import pytest

from sibyl.monitoring.anomaly_explainer import (
    _DEFAULT_TEMPLATE,
    _TEMPLATES,
    AnomalyContext,
    AnomalyExplainer,
)

# ---------------------------------------------------------------------------
# AnomalyContext
# ---------------------------------------------------------------------------


class TestAnomalyContext:
    """AnomalyContext construction, defaults, and immutability."""

    def test_default_values(self):
        ctx = AnomalyContext(anomaly_type="psi_drift")
        assert ctx.anomaly_type == "psi_drift"
        assert ctx.feature_name is None
        assert ctx.current_value == 0.0
        assert ctx.reference_value == 0.0
        assert ctx.threshold == 0.0
        assert ctx.metadata == {}

    def test_custom_values(self):
        ctx = AnomalyContext(
            anomaly_type="cusum_break",
            feature_name="ret_1d",
            current_value=7.5,
            reference_value=3.0,
            threshold=5.0,
            metadata={"direction": "up"},
        )
        assert ctx.anomaly_type == "cusum_break"
        assert ctx.feature_name == "ret_1d"
        assert ctx.current_value == 7.5
        assert ctx.reference_value == 3.0
        assert ctx.threshold == 5.0
        assert ctx.metadata == {"direction": "up"}

    def test_frozen_immutable(self):
        ctx = AnomalyContext(anomaly_type="psi_drift")
        with pytest.raises(FrozenInstanceError):
            ctx.anomaly_type = "other"  # type: ignore[misc]

    def test_frozen_cannot_set_new_attr(self):
        ctx = AnomalyContext(anomaly_type="psi_drift")
        with pytest.raises(FrozenInstanceError):
            ctx.new_field = 42  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Template explanations
# ---------------------------------------------------------------------------


class TestTemplateExplanations:
    """Each known anomaly type produces the correct template output."""

    def test_psi_drift(self):
        ctx = AnomalyContext(
            anomaly_type="psi_drift",
            feature_name="ret_1d",
            current_value=0.312,
            threshold=0.25,
        )
        explainer = AnomalyExplainer()
        result = explainer.explain(ctx)
        assert "ret_1d" in result
        assert "0.312" in result
        assert "0.250" in result
        assert "regime change" in result

    def test_cusum_break(self):
        ctx = AnomalyContext(
            anomaly_type="cusum_break",
            feature_name="price_btc",
            current_value=7.50,
            threshold=5.00,
        )
        result = AnomalyExplainer().explain(ctx)
        assert "price_btc" in result
        assert "7.50" in result
        assert "5.00" in result
        assert "Structural break" in result
        assert "pausing entries" in result

    def test_data_stale(self):
        ctx = AnomalyContext(
            anomaly_type="data_stale",
            feature_name="BTC_1h.parquet",
            current_value=4.5,
            threshold=2.0,
        )
        result = AnomalyExplainer().explain(ctx)
        assert "BTC_1h.parquet" in result
        assert "4.5h" in result
        assert "2.0h" in result
        assert "fetcher pipeline" in result

    def test_vpin_toxic(self):
        ctx = AnomalyContext(
            anomaly_type="vpin_toxic",
            current_value=0.852,
            threshold=0.700,
        )
        result = AnomalyExplainer().explain(ctx)
        assert "0.852" in result
        assert "0.700" in result
        assert "Informed trading" in result

    def test_calibration_drift(self):
        ctx = AnomalyContext(
            anomaly_type="calibration_drift",
            current_value=0.150,
            threshold=0.100,
        )
        result = AnomalyExplainer().explain(ctx)
        assert "0.150" in result
        assert "0.100" in result
        assert "recalibration" in result

    def test_feature_health(self):
        ctx = AnomalyContext(
            anomaly_type="feature_health",
            feature_name="vol_24h",
            current_value=0.15,
            threshold=0.05,
        )
        result = AnomalyExplainer().explain(ctx)
        assert "vol_24h" in result
        # NaN ratio formatted as percentage: 15.00%
        assert "15.00%" in result
        assert "5.00%" in result
        assert "gaps" in result


class TestDefaultTemplate:
    """Unknown anomaly types use the default fallback template."""

    def test_unknown_type_with_feature(self):
        ctx = AnomalyContext(
            anomaly_type="cosmic_ray",
            feature_name="momentum_7d",
            current_value=99.1234,
            threshold=50.0,
        )
        result = AnomalyExplainer().explain(ctx)
        assert "cosmic_ray" in result
        assert "momentum_7d" in result
        assert "99.1234" in result
        assert "50.0000" in result

    def test_unknown_type_without_feature(self):
        """None feature_name is omitted gracefully from the default template."""
        ctx = AnomalyContext(
            anomaly_type="cosmic_ray",
            current_value=1.0,
            threshold=0.5,
        )
        result = AnomalyExplainer().explain(ctx)
        assert "cosmic_ray" in result
        # Should NOT contain "in 'None'"
        assert "None" not in result
        assert "1.0000" in result

    def test_default_template_format_string_present(self):
        """Ensure _DEFAULT_TEMPLATE has the expected placeholders."""
        assert "{anomaly_type}" in _DEFAULT_TEMPLATE
        assert "{feature_part}" in _DEFAULT_TEMPLATE
        assert "{current_value" in _DEFAULT_TEMPLATE
        assert "{threshold" in _DEFAULT_TEMPLATE


# ---------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------


class TestExplainBatch:
    """explain_batch returns a list of explanations."""

    def test_batch_returns_same_length(self):
        contexts = [
            AnomalyContext(
                anomaly_type="psi_drift",
                feature_name="f1",
                current_value=0.3,
                threshold=0.25,
            ),
            AnomalyContext(
                anomaly_type="cusum_break",
                feature_name="f2",
                current_value=6.0,
                threshold=5.0,
            ),
            AnomalyContext(anomaly_type="vpin_toxic", current_value=0.8, threshold=0.7),
        ]
        results = AnomalyExplainer().explain_batch(contexts)
        assert len(results) == 3
        assert all(isinstance(r, str) for r in results)

    def test_empty_batch(self):
        results = AnomalyExplainer().explain_batch([])
        assert results == []

    def test_single_item_batch(self):
        ctx = AnomalyContext(anomaly_type="calibration_drift", current_value=0.2, threshold=0.1)
        results = AnomalyExplainer().explain_batch([ctx])
        assert len(results) == 1
        assert "recalibration" in results[0]


# ---------------------------------------------------------------------------
# LLM mode — disabled by default
# ---------------------------------------------------------------------------


class TestLLMDisabled:
    """LLM enrichment is disabled unless all conditions are met."""

    def test_llm_disabled_by_default(self):
        explainer = AnomalyExplainer()
        assert not explainer._use_llm

    def test_llm_disabled_without_api_key(self):
        explainer = AnomalyExplainer(use_llm=True, api_key=None)
        assert not explainer._use_llm

    def test_llm_disabled_when_anthropic_missing(self):
        with patch("sibyl.monitoring.anomaly_explainer._HAS_ANTHROPIC", False):
            explainer = AnomalyExplainer(use_llm=True, api_key="sk-test-key")
            assert not explainer._use_llm

    def test_llm_disabled_when_use_llm_false(self):
        explainer = AnomalyExplainer(use_llm=False, api_key="sk-test-key")
        assert not explainer._use_llm

    def test_template_returned_when_llm_disabled(self):
        """Even if api_key is set, template is returned when use_llm=False."""
        ctx = AnomalyContext(
            anomaly_type="psi_drift",
            feature_name="f1",
            current_value=0.3,
            threshold=0.25,
        )
        explainer = AnomalyExplainer(use_llm=False, api_key="sk-test")
        result = explainer.explain(ctx)
        assert "regime change" in result


# ---------------------------------------------------------------------------
# LLM mode — mocked
# ---------------------------------------------------------------------------


class TestLLMEnabled:
    """LLM enrichment with mocked anthropic client."""

    def _make_explainer_with_mock(self) -> tuple[AnomalyExplainer, MagicMock]:
        """Create an explainer with a mocked anthropic client."""
        mock_client = MagicMock()
        with patch("sibyl.monitoring.anomaly_explainer._HAS_ANTHROPIC", True):
            with patch("sibyl.monitoring.anomaly_explainer.anthropic") as mock_anthropic:
                mock_anthropic.Anthropic.return_value = mock_client
                explainer = AnomalyExplainer(use_llm=True, api_key="sk-test-key")
        # Directly set the client to our mock
        explainer._client = mock_client
        return explainer, mock_client

    def test_llm_returns_enriched_text(self):
        explainer, mock_client = self._make_explainer_with_mock()

        # Mock the API response
        mock_response = MagicMock()
        mock_content = MagicMock()
        mock_content.text = "Enhanced: PSI drift in ret_1d suggests a regime shift."
        mock_response.content = [mock_content]
        mock_client.messages.create.return_value = mock_response

        ctx = AnomalyContext(
            anomaly_type="psi_drift",
            feature_name="ret_1d",
            current_value=0.312,
            threshold=0.25,
        )
        result = explainer.explain(ctx)
        assert result == "Enhanced: PSI drift in ret_1d suggests a regime shift."
        mock_client.messages.create.assert_called_once()

    def test_llm_fallback_on_api_error(self):
        explainer, mock_client = self._make_explainer_with_mock()
        mock_client.messages.create.side_effect = RuntimeError("API timeout")

        ctx = AnomalyContext(
            anomaly_type="psi_drift",
            feature_name="ret_1d",
            current_value=0.312,
            threshold=0.25,
        )
        result = explainer.explain(ctx)
        # Should fall back to template
        assert "ret_1d" in result
        assert "0.312" in result
        assert "regime change" in result

    def test_llm_fallback_on_empty_response(self):
        explainer, mock_client = self._make_explainer_with_mock()

        mock_response = MagicMock()
        mock_content = MagicMock()
        mock_content.text = ""
        mock_response.content = [mock_content]
        mock_client.messages.create.return_value = mock_response

        ctx = AnomalyContext(
            anomaly_type="cusum_break",
            feature_name="price",
            current_value=6.0,
            threshold=5.0,
        )
        result = explainer.explain(ctx)
        # Empty LLM response falls back to template
        assert "Structural break" in result


# ---------------------------------------------------------------------------
# Template coverage
# ---------------------------------------------------------------------------


class TestTemplateCoverage:
    """All 6 known anomaly types have templates."""

    EXPECTED_TYPES = {
        "psi_drift",
        "cusum_break",
        "data_stale",
        "vpin_toxic",
        "calibration_drift",
        "feature_health",
    }

    def test_all_types_present(self):
        assert set(_TEMPLATES.keys()) == self.EXPECTED_TYPES

    @pytest.mark.parametrize("anomaly_type", sorted(EXPECTED_TYPES))
    def test_template_not_empty(self, anomaly_type: str):
        assert len(_TEMPLATES[anomaly_type]) > 0

    @pytest.mark.parametrize("anomaly_type", sorted(EXPECTED_TYPES))
    def test_each_type_produces_nonempty_string(self, anomaly_type: str):
        ctx = AnomalyContext(
            anomaly_type=anomaly_type,
            feature_name="test_feature",
            current_value=1.0,
            reference_value=0.5,
            threshold=0.8,
        )
        result = AnomalyExplainer().explain(ctx)
        assert isinstance(result, str)
        assert len(result) > 0
