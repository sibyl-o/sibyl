"""Stub PredictionModel for the futures domain.

Futures overlay strategies (``TSMOMStrategy``, ``EquityIndexBetaHedge``)
emit ``Signal`` objects directly from price-series / book-exposure
inputs — they do not consult a per-contract probability estimate. The
DomainPlugin ABC nevertheless requires a ``PredictionModel``, so this
file ships a deterministic 0.5-probability placeholder.

When (if) a probability-based futures strategy ever joins the pipeline,
swap this for a real model — the plugin / parser stay as-is.
"""

from __future__ import annotations

from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel


class FuturesPredictionModel(PredictionModel):
    """Constant-0.5 placeholder. Always returns ``confidence = 0.0``.

    A ``confidence = 0.0`` output causes the DirectionalStrategy gate to
    reject the signal, so this model is safe even if accidentally wired
    into a probability-based execution path.
    """

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        return {
            "probability": 0.5,
            "confidence": 0.0,
            "note": "futures-domain stub — strategies emit signals directly",
        }
