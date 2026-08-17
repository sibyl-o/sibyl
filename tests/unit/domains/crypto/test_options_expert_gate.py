"""Regression tests for OPS #2875: options expert counted as unexpected failure
during walk-forward backtesting, blocking the quality gate.

Root cause: `_expert_results` unconditionally included {"options": None} even
when the context had no options data (options_summaries / implied_vol).  That
made it an "unexpected" failure (not in _unavailable_experts), so
expert_failures_unexpected=1 with active_experts=[] produced a 1/1 (100%)
ratio that exceeded the 50% quality-gate threshold.

Fix: only include "options" in _expert_results when the context actually
carried options input data.  Absence of options data is expected in backtesting
and must not count against the failure ratio.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.model import _EXPERT_SPECS, CryptoPredictionModel


def _future_metadata(asset: str = "BTC", strike: int = 100_000) -> ContractMetadata:
    expiry = datetime.now(UTC) + timedelta(days=30)
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=f"KXBTC-ops2875-T{strike}",
        extra={
            "asset": asset,
            "strike": strike,
            "expiry_year": expiry.year,
            "expiry_month": expiry.month,
            "expiry_day": expiry.day,
        },
    )


def _daily_prices(n: int = 120, price: float = 100_000.0) -> pd.DataFrame:
    """Minimal daily OHLCV frame for predict_full context."""
    rng = np.random.default_rng(42)
    now = datetime.now(UTC)
    dates = pd.date_range(end=now, periods=n, freq="D", tz="UTC")
    close = price * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    return pd.DataFrame(
        {
            "date": dates,
            "timestamp": dates,
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": rng.uniform(1e6, 1e7, n),
        }
    )


def _fake_ml_result(n_features: int = 4) -> dict[str, Any]:
    """Minimal result dict that satisfies predict_full's post-ml-path logic."""
    feat_names = tuple(f"feat_{i}" for i in range(n_features))
    features = {name: float(i) for i, name in enumerate(feat_names)}
    return {
        "probability": 0.65,
        "confidence": 0.80,
        "should_trade": True,
        "_features": features,
        "_model_feature_names": feat_names,
        "model_type": "crypto_ml",
        "asset": "BTC",
        "strike": 100_000,
        "spot": 100_000.0,
        "spot_is_live": True,
        "tte_years": 0.082,
        "vol": 0.65,
        "top_features": {},
        "n_features": n_features,
        "prob_lower": 0.55,
        "prob_upper": 0.75,
        "drift_scale": 0.0,
        "conformal_lower": None,
        "conformal_upper": None,
    }


class TestOptionsExpertGate:
    """OPS #2875 regression: options expert must not count as an unexpected
    failure when the prediction context lacks options data."""

    def _model_with_mocked_ml(self, monkeypatch) -> CryptoPredictionModel:
        """Build a baseline model whose ML path is shimmed to return a valid
        result so the expert-loop code is exercised.

        No btc_price is passed so BTC is NOT in _spot_live_assets.  Tests that
        need a live spot call model.set_spot_price() explicitly.
        """
        model = CryptoPredictionModel()
        model.load()

        # Trick the ML-path guard: non-None _xgb_model routes into _predict_ml.
        model._xgb_model = object()  # sentinel — never called directly
        model._loaded = True
        model._feature_names = list(_fake_ml_result()["_model_feature_names"])

        fake_result = _fake_ml_result()

        # Shim _predict_ml and _predict_baseline so no real artifacts are needed.
        monkeypatch.setattr(model, "_predict_ml", lambda *_a, **_kw: dict(fake_result))
        monkeypatch.setattr(
            model,
            "_predict_baseline",
            lambda *_a, **_kw: {"probability": 0.65, "should_trade": True},
        )

        # _unavailable_experts is only populated when load() follows the ML-
        # artifact path; in baseline mode it stays empty.  Mirror what the
        # production ML load does: mark ALL _EXPERT_SPECS subdirs as
        # unavailable so none of the 13 DL experts count as unexpected failures.
        model._unavailable_experts = {spec.subdir for spec in _EXPERT_SPECS}

        return model

    # ------------------------------------------------------------------
    # Core regression: no options context → options NOT an unexpected failure
    # ------------------------------------------------------------------

    def test_no_options_context_zero_unexpected_failures(self, monkeypatch):
        """Backtest context (OHLCV-only) must not trigger expert_failures."""
        model = self._model_with_mocked_ml(monkeypatch)
        metadata = _future_metadata()
        prices = _daily_prices()

        # Backtest context: prices + as_of only, no options data.
        result = model.predict_full(
            metadata.raw_id,
            metadata,
            prices=prices,
            as_of=prices["date"].iloc[-1].to_pydatetime(),
        )

        assert result is not None, "predict_full returned None — no signal at all"
        assert result.get("expert_failures_unexpected", 0) == 0, (
            f"Options expert counted as unexpected failure: "
            f"expert_failures_unexpected={result.get('expert_failures_unexpected')}, "
            f"active_experts={result.get('active_experts')}"
        )

    def test_no_options_context_options_absent_from_result(self, monkeypatch):
        """'options' key must not appear in active_experts OR contribute to
        expert_failures when context has no options data."""
        model = self._model_with_mocked_ml(monkeypatch)
        metadata = _future_metadata()
        prices = _daily_prices()

        result = model.predict_full(
            metadata.raw_id,
            metadata,
            prices=prices,
            as_of=prices["date"].iloc[-1].to_pydatetime(),
        )
        assert result is not None
        active = result.get("active_experts", [])
        assert "options" not in active, (
            "options expert appeared in active_experts without options context"
        )
        # expert_failures is the TOTAL count (expected + unexpected).
        # Without any options context all expert failures are expected-missing
        # DL experts — expert_failures_unexpected must be 0.
        assert result.get("expert_failures_unexpected", 0) == 0

    # ------------------------------------------------------------------
    # Contrast: with options context → options IS tracked (may fail)
    # ------------------------------------------------------------------

    def test_with_implied_vol_context_options_tracked(self, monkeypatch):
        """When implied_vol is in context the options expert IS included in the
        tally — a failure there IS unexpected and must surface as such."""
        model = self._model_with_mocked_ml(monkeypatch)
        metadata = _future_metadata()
        prices = _daily_prices()

        # Provide implied_vol — now the options expert is expected to run.
        # It will still return None (no live spot, _live_spot returns None
        # because set_spot_price was never called with "BTC"), but that
        # failure is now correctly counted.
        result = model.predict_full(
            metadata.raw_id,
            metadata,
            prices=prices,
            as_of=prices["date"].iloc[-1].to_pydatetime(),
            implied_vol=0.80,  # options context present
        )
        assert result is not None
        # With options context present, a None options result IS unexpected.
        assert result.get("expert_failures_unexpected", 0) >= 1, (
            "Expected options expert to appear as an unexpected failure when "
            "implied_vol was provided but the calculation returned None"
        )

    def test_with_live_spot_and_implied_vol_options_can_succeed(self, monkeypatch):
        """With a live spot price and implied vol the options expert can produce
        a real probability — it must appear in active_experts."""
        model = self._model_with_mocked_ml(monkeypatch)
        model.set_spot_price("BTC", 100_000.0)  # registers as live
        metadata = _future_metadata(strike=105_000)  # OTM call
        prices = _daily_prices()

        result = model.predict_full(
            metadata.raw_id,
            metadata,
            prices=prices,
            as_of=prices["date"].iloc[-1].to_pydatetime(),
            implied_vol=0.65,
        )
        assert result is not None
        active = result.get("active_experts", [])
        assert "options" in active, (
            "options expert should appear in active_experts when live spot + "
            f"implied_vol are both present (active={active})"
        )
        assert result.get("expert_failures_unexpected", 0) == 0
