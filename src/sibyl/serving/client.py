"""gRPC model serving client -- drop-in replacement for local inference.

Usage:
    client = ModelServingClient("localhost:50051")
    if client.connected:
        prob = client.predict("crypto", "tft", sequence=seq)

    # Batch all DL experts in one round-trip:
    probs = client.ensemble_predict([
        {"domain": "crypto", "model_name": "tft", "sequence": seq.tolist()},
        {"domain": "crypto", "model_name": "mamba", "sequence": seq.tolist()},
    ])
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class ModelServingClient:
    """Client for the gRPC model serving server.

    Designed as a drop-in for local model inference. Falls back gracefully
    when server is unavailable.
    """

    def __init__(
        self,
        server_address: str = "localhost:50051",
        timeout_seconds: float = 5.0,
        retry_count: int = 2,
        use_tls: bool = False,
    ) -> None:
        self._address = server_address
        self._timeout = timeout_seconds
        self._retry_count = retry_count
        self._use_tls = use_tls
        self._connected = False
        self._server: Any = None  # In-process server for testing

    def connect_to_server(self, server: Any) -> None:
        """Connect to an in-process server (for testing or local serving)."""
        self._server = server
        self._connected = True

    @property
    def connected(self) -> bool:
        """Whether the client has a live connection."""
        return self._connected

    def connect(self) -> bool:
        """Attempt to connect to the gRPC server."""
        if self._server is not None:
            self._connected = True
            return True

        try:
            import grpc

            # Default (use_tls=False) uses an insecure channel, which is
            # safe when the server runs on localhost (the default address).
            # Set use_tls=True when connecting over a network to use a
            # TLS-encrypted channel.
            if self._use_tls:
                channel = grpc.secure_channel(
                    self._address,
                    grpc.ssl_channel_credentials(),
                )
            else:
                channel = grpc.insecure_channel(self._address)
            # Try a quick health check
            try:
                grpc.channel_ready_future(channel).result(timeout=2.0)
                self._connected = True
                logger.info("Connected to model server at %s", self._address)
                return True
            except grpc.FutureTimeoutError:
                self._connected = False
                logger.debug("Model server at %s not available", self._address)
                return False
        except ImportError:
            logger.debug("grpcio not installed, model serving client disabled")
            self._connected = False
            return False
        except Exception:
            self._connected = False
            return False

    def predict(
        self,
        domain: str,
        model_name: str,
        features: list[float] | None = None,
        sequence: list[float] | None = None,
        lookback: int = 0,
        n_features: int = 0,
    ) -> float | None:
        """Single model prediction. Returns None on failure."""
        if not self._connected:
            return None

        if self._server is not None:
            try:
                return self._server.predict(  # type: ignore[no-any-return]
                    domain,
                    model_name,
                    features,
                    sequence,
                    lookback,
                    n_features,
                )
            except Exception:
                logger.debug("In-process predict failed", exc_info=True)
                return None

        # gRPC call would go here in full implementation
        return None

    def ensemble_predict(
        self,
        expert_requests: list[dict[str, Any]],
    ) -> dict[str, float]:
        """Batch multiple expert predictions in one call.

        Returns dict mapping "domain/model_name" to probability.
        Empty dict on failure.
        """
        if not self._connected:
            return {}

        if self._server is not None:
            try:
                return self._server.ensemble_predict(expert_requests)  # type: ignore[no-any-return]
            except Exception:
                logger.debug("In-process ensemble_predict failed", exc_info=True)
                return {}

        # gRPC call would go here in full implementation
        return {}

    def health_check(self) -> dict[str, Any] | None:
        """Server health check. Returns None if not connected."""
        if not self._connected:
            return None

        if self._server is not None:
            return self._server.health_check()  # type: ignore[no-any-return]

        return None

    def list_models(self) -> list[dict[str, Any]]:
        """List models on the server."""
        if not self._connected:
            return []

        if self._server is not None:
            return self._server.list_models()  # type: ignore[no-any-return]

        return []
