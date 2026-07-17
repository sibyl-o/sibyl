"""The ledger's account prefix must mean 'real money', not 'a broker exists'.

2026-07-17 review RC-1: reconcilers/alpaca.py hardcoded "live:equities-alpaca"
regardless of AlpacaClient.is_paper, so nav.py folded $171,028.01 of Alpaca
PAPER into live_cash/live_value and Pulse rendered it as "real capital".
"""

from unittest.mock import MagicMock

from sibyl.positions.reconcilers.alpaca import AlpacaReconciler


def test_paper_client_yields_broker_paper_prefix() -> None:
    client = MagicMock()
    client.is_paper = True
    rec = AlpacaReconciler(client=client)
    assert rec.account == "broker-paper:equities-alpaca"


def test_live_client_yields_live_prefix() -> None:
    client = MagicMock()
    client.is_paper = False
    rec = AlpacaReconciler(client=client)
    assert rec.account == "live:equities-alpaca"


def test_explicit_account_still_wins() -> None:
    client = MagicMock()
    client.is_paper = True
    rec = AlpacaReconciler(client=client, account="live:custom")
    assert rec.account == "live:custom"
