"""gRPC model serving for remote DL expert inference.

Optional dependency: install with ``pip install 'sibyl[serving]'``.

Architecture:
    ModelServingServer (GPU machine) <- gRPC -> ModelServingClient (trading machine)

The client is a drop-in for predict_proba() / predict_single() calls,
batching multiple expert predictions into a single EnsemblePredict RPC.

Status (2026-06-04): DEFERRED SCAFFOLD. This package is intentionally
incomplete — ``server.py`` has no ``__main__`` entrypoint and the proto stubs
in ``proto/`` are never generated (no committed ``*_pb2*.py``; nothing runs
``grpc_tools.protoc``). It is a placeholder for a future GPU-offload serving
path once >=5 DL experts justify it. It is NOT deferred by ADR-005 (ADR-005 §5
defers the PPO RL agent + deep-hedger NN training only). The dead
``sibyl-model-server.service`` unit (a no-op crash-loop) was removed 2026-06-04;
completing this path needs a ``__main__`` + protoc codegen + a real DL-expert
caller first.
"""

from sibyl.serving.manifest import ServingManifest

__all__ = ["ServingManifest"]
