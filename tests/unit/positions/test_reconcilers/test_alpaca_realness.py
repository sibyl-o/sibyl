"""The ledger's account prefix must mean 'real money', not 'a broker exists'.

2026-07-17 review RC-1: reconcilers/alpaca.py hardcoded "live:equities-alpaca"
regardless of AlpacaClient.is_paper, so nav.py folded $171,028.01 of Alpaca
PAPER into live_cash/live_value and Pulse rendered it as "real capital".

Follow-up (same review, Critical): renaming the account changes the composite
UPSERT key (account, contract_id, side) / (account, broker) — rows written
under the retired prefix would be frozen forever and nav.py's live: fold would
keep counting them. reconcile() therefore starts with an idempotent
legacy-prefix ADOPTION step, tested here at the wiring level (the SQL itself
is covered in test_ledger.py / test_balances.py).
"""

import logging
from unittest.mock import AsyncMock, MagicMock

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


# ── legacy-prefix adoption (reconcile() re-keys the OTHER prefix's rows) ──


def _reconciler(
    *, is_paper: bool, account: str | None = None
) -> tuple[AlpacaReconciler, MagicMock, MagicMock, MagicMock]:
    client = MagicMock()
    client.is_paper = is_paper
    client.get_positions = AsyncMock(return_value=[])
    ledger = MagicMock()
    ledger.reassign_account.return_value = (0, 0)
    balances = MagicMock()
    balances.reassign_account.return_value = (0, 0)
    kwargs = {} if account is None else {"account": account}
    rec = AlpacaReconciler(client=client, ledger=ledger, balances=balances, **kwargs)
    return rec, client, ledger, balances


class TestLegacyAdoption:
    def test_paper_mode_adopts_legacy_live_rows(self) -> None:
        rec, _client, ledger, balances = _reconciler(is_paper=True)
        result = rec.reconcile()
        assert result.errors == []
        ledger.reassign_account.assert_called_once_with(
            old_account="live:equities-alpaca",
            new_account="broker-paper:equities-alpaca",
        )
        balances.reassign_account.assert_called_once_with(
            old_account="live:equities-alpaca",
            new_account="broker-paper:equities-alpaca",
        )

    def test_live_mode_adopts_legacy_broker_paper_rows(self) -> None:
        # Symmetric — a future paper→live flip self-heals the same way.
        rec, _client, ledger, balances = _reconciler(is_paper=False)
        rec.reconcile()
        ledger.reassign_account.assert_called_once_with(
            old_account="broker-paper:equities-alpaca",
            new_account="live:equities-alpaca",
        )
        balances.reassign_account.assert_called_once_with(
            old_account="broker-paper:equities-alpaca",
            new_account="live:equities-alpaca",
        )

    def test_custom_account_opts_out_of_adoption(self) -> None:
        # An explicit account= override is an operator statement — adoption
        # must never re-key foreign rows onto a custom label.
        rec, _client, ledger, balances = _reconciler(is_paper=True, account="live:custom")
        rec.reconcile()
        ledger.reassign_account.assert_not_called()
        balances.reassign_account.assert_not_called()

    def test_adoption_moves_are_logged_at_info(self, caplog) -> None:
        rec, _client, ledger, _balances = _reconciler(is_paper=True)
        ledger.reassign_account.return_value = (3, 1)
        with caplog.at_level(logging.INFO, logger="sibyl.positions.reconcilers.alpaca"):
            rec.reconcile()
        adopted = [r.getMessage() for r in caplog.records if "adopted" in r.getMessage()]
        assert any("3" in m and "1" in m for m in adopted)

    def test_steady_state_adoption_is_silent(self, caplog) -> None:
        # (0, 0) = nothing to adopt — the normal case must not spam logs.
        rec, _client, _ledger, _balances = _reconciler(is_paper=True)
        with caplog.at_level(logging.INFO, logger="sibyl.positions.reconcilers.alpaca"):
            rec.reconcile()
        assert not [r for r in caplog.records if "adopted" in r.getMessage()]

    def test_adoption_failure_is_loud_but_never_blocks_reconcile(self) -> None:
        rec, client, ledger, _balances = _reconciler(is_paper=True)
        ledger.reassign_account.side_effect = RuntimeError("pg down")
        result = rec.reconcile()
        assert any("adoption" in e for e in result.errors)
        # The broker pull still ran — adoption is a repair step, not a gate.
        assert client.get_positions.await_count == 1

    def test_balance_adoption_failure_is_also_loud(self) -> None:
        """Panel review 2026-07-17: the balance row is the BIG number — a
        stranded legacy live: cash reading keeps being folded into nav.py's
        real-capital tier until adoption succeeds. A debug-swallow hid that;
        it must land in result.errors like the positions side."""
        rec, client, _ledger, balances = _reconciler(is_paper=True)
        balances.reassign_account.side_effect = RuntimeError("pg down")
        result = rec.reconcile()
        assert any("balance adoption" in e for e in result.errors)
        # Still never blocks the broker pull.
        assert client.get_positions.await_count == 1
