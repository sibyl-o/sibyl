"""Interactive Brokers TWS API exchange adapter.

Supports equities, CME crypto futures, and ForecastEx prediction markets
through a single IBKR account. Requires IB Gateway or TWS running locally.

Install dependency: ``pip install ib_async``
"""

from sibyl.exchanges.ibkr.auth import IBKRAuth
from sibyl.exchanges.ibkr.client import IBKRClient

__all__ = ["IBKRAuth", "IBKRClient"]
