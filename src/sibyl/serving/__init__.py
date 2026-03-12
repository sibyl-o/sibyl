"""gRPC model serving for remote DL expert inference.

Optional dependency: install with ``pip install 'sibyl[serving]'``.

Architecture:
    ModelServingServer (GPU machine) <- gRPC -> ModelServingClient (trading machine)

The client is a drop-in for predict_proba() / predict_single() calls,
batching multiple expert predictions into a single EnsemblePredict RPC.
"""

from sibyl.serving.manifest import ServingManifest

__all__ = ["ServingManifest"]
