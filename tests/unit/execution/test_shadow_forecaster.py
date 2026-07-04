"""Phase 1 Task 1: ``ShadowForecaster`` core — identity, fail-soft observe, explicit
mint+record.

Fakes only (no PG, no disk, no network) — the plan's injected-ports contract:
``ledger`` / ``registry_fetch`` / ``model_loader`` are all test doubles. Task 1
does not exercise ``maybe_reload()`` (Task 2) — tests set ``_entry``/``_model``
directly, exactly as ``maybe_reload`` will do once it lands.

The mis-attribution regression test (a) is THE most important test in this
phase: a shadow prediction must carry the SHADOW's explicit
``(model_id, model_version)``, never anything inferred from config/registry
state at record time.
"""

from __future__ import annotations

from typing import Any

from sibyl.execution.shadow_forecaster import ShadowForecaster
from sibyl.models.registry import ModelEntry
from sibyl.trading.signal import Signal


class _FakeLedger:
    """Captures ``record_prediction`` calls; always returns a fixed prediction id."""

    def __init__(self, *, return_value: str | None = "pid-1") -> None:
        self.calls: list[Signal] = []
        self.call_kwargs: list[dict[str, Any]] = []
        self._return_value = return_value

    def record_prediction(
        self, signal: Signal, *, market_price_cents: int | None = None, **kwargs: Any
    ) -> str | None:
        self.calls.append(signal)
        self.call_kwargs.append({"market_price_cents": market_price_cents, **kwargs})
        return self._return_value


class _FakeModel:
    """Fake ``CryptoPredictionModel``-shaped model: ``predict_full`` returns the
    real ``probability``/``confidence`` key shape (verify-note 2)."""

    def __init__(
        self,
        *,
        probability: float = 0.65,
        confidence: float = 0.8,
        raise_error: bool = False,
    ) -> None:
        self.probability = probability
        self.confidence = confidence
        self.raise_error = raise_error
        self.calls: list[tuple[str, Any, dict[str, Any]]] = []

    def predict_full(self, contract_id: str, metadata: Any, **context: Any) -> dict[str, Any]:
        self.calls.append((contract_id, metadata, context))
        if self.raise_error:
            raise RuntimeError("boom: predict_full exploded")
        return {"probability": self.probability, "confidence": self.confidence}


def _entry(
    *, model_id: str = "crypto_v14_shadow", version: int = 3, path: str = "/models/crypto_v14"
) -> ModelEntry:
    return ModelEntry(
        model_id=model_id,
        domain="crypto",
        version=version,
        path=path,
        status="shadow_production",
        trained_at="2026-07-01T00:00:00Z",
        registered_at="2026-07-01T00:00:00Z",
        n_features=53,
    )


def _forecaster(
    ledger: Any,
    *,
    entry: ModelEntry | None = None,
    model: Any = None,
) -> ShadowForecaster:
    """Build a forecaster with (optionally) a pre-loaded model+entry — the state
    ``maybe_reload()`` (Task 2) will populate; Task 1 sets it directly."""
    fc = ShadowForecaster(
        ledger,
        registry_fetch=lambda: None,
        model_loader=lambda path: None,
    )
    fc._entry = entry
    fc._model = model
    return fc


def _context() -> dict[str, Any]:
    return {"spot_price": 62000.0, "data_freshness": {}}


# (a) THE mis-attribution regression test ------------------------------------


def test_observe_records_one_row_with_explicit_shadow_identity():
    ledger = _FakeLedger()
    entry = _entry(model_id="crypto_v14_shadow", version=3, path="/models/crypto_v14")
    model = _FakeModel(probability=0.65, confidence=0.8)
    fc = _forecaster(ledger, entry=entry, model=model)

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert len(ledger.calls) == 1
    sig = ledger.calls[0]
    # The keystone assertion: identity is the SHADOW's, minted explicitly —
    # never inferred from any config/registry lookup inside the record path.
    assert sig.metadata["model_id"] == "crypto_v14_shadow"
    assert sig.metadata["model_version"] == 3
    assert sig.metadata["model_dir"] == "/models/crypto_v14"
    assert sig.metadata["forecast_prob"] == 0.65
    assert sig.contract_id == "KXBTC-26JUL0508-B62000"
    assert fc.recorded == 1
    assert fc.errors == 0


# (b) own seen-set: second observe on the same contract does not double-record


def test_observe_same_contract_twice_records_once():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=_entry(), model=_FakeModel())

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)
    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert len(ledger.calls) == 1


# (c) independent dedup state: a production-side seen-set must NOT block the shadow


def test_observe_not_blocked_by_production_forecast_seen():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=_entry(), model=_FakeModel())

    # Simulate LiveTrader._forecast_seen-style state that ALREADY contains this
    # contract for the production identity — the forecaster keeps its OWN
    # dedup set and must not consult (or share) this one.
    production_forecast_seen = {"KXBTC-26JUL0508-B62000"}

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert len(ledger.calls) == 1  # shadow recorded despite production's seen-set
    assert "KXBTC-26JUL0508-B62000" in production_forecast_seen  # untouched, unread
    assert fc._seen == {"KXBTC-26JUL0508-B62000"}  # forecaster's OWN state


# (d) fail-soft: predict_full raising must never propagate


def test_observe_predict_full_raises_is_swallowed():
    ledger = _FakeLedger()
    model = _FakeModel(raise_error=True)
    fc = _forecaster(ledger, entry=_entry(), model=model)

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert ledger.calls == []
    assert fc.errors == 1
    assert fc.recorded == 0
    # Not marked seen — a failed observe must be retryable next cycle.
    assert "KXBTC-26JUL0508-B62000" not in fc._seen


# (e) idle when no model loaded — not an error


def test_observe_with_no_model_loaded_is_idle_not_error():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=None, model=None)

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert ledger.calls == []
    assert fc.errors == 0
    assert fc.recorded == 0
