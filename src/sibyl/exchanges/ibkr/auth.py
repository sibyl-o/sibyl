"""
IBKR TWS API connection configuration.

Unlike REST-based exchanges, IBKR authenticates through IB Gateway or TWS
which runs locally and handles the actual authentication after a manual login.
The Python side just needs host:port:clientId to connect.

Paper trading: port 4002 (Gateway) or 7497 (TWS)
Live trading:  port 4001 (Gateway) or 7496 (TWS)

Usage:
    from sibyl.exchanges.ibkr.auth import IBKRAuth

    auth = IBKRAuth.from_env()  # or IBKRAuth(host="127.0.0.1", port=4002)
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
PAPER_PORT = 4002  # IB Gateway paper
LIVE_PORT = 4001  # IB Gateway live
TWS_PAPER_PORT = 7497
TWS_LIVE_PORT = 7496


@dataclass(frozen=True)
class IBKRAuth:
    """IBKR connection parameters.

    IB Gateway/TWS handles the actual authentication.
    We just connect to the local socket.

    Attributes:
        host: Gateway/TWS host (usually localhost).
        port: Gateway/TWS port.
        client_id: Unique client ID (multiple connections need different IDs).
        paper: Whether this is a paper trading connection.
        timeout_seconds: Connection timeout.
    """

    host: str = DEFAULT_HOST
    port: int = PAPER_PORT
    client_id: int = 1
    paper: bool = True
    timeout_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> IBKRAuth:
        """Load connection config from environment variables.

        Expects (all optional with defaults):
            IBKR_HOST      -- Gateway host (default: 127.0.0.1)
            IBKR_PORT      -- Gateway port (default: 4002 paper, 4001 live)
            IBKR_CLIENT_ID -- Client ID (default: 1)
            IBKR_PAPER     -- "true" (default) or "false"
        """
        paper_str = os.environ.get("IBKR_PAPER", "true").lower()
        paper = paper_str in ("true", "1", "yes")

        host = os.environ.get("IBKR_HOST", DEFAULT_HOST)
        default_port = PAPER_PORT if paper else LIVE_PORT
        port = int(os.environ.get("IBKR_PORT", str(default_port)))
        client_id = int(os.environ.get("IBKR_CLIENT_ID", "1"))

        logger.info(
            "IBKR connection: %s:%d (client_id=%d, paper=%s)",
            host,
            port,
            client_id,
            paper,
        )
        return cls(host=host, port=port, client_id=client_id, paper=paper)

    @property
    def is_gateway(self) -> bool:
        """True if connecting to IB Gateway (vs TWS)."""
        return self.port in (PAPER_PORT, LIVE_PORT)
