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
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sibyl.positions.reconcilers.alpaca import AlpacaReconciler
from unit.positions.test_reconcilers._broker_snapshots import serve_snapshots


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
    serve_snapshots(client)
    ledger = MagicMock()
    ledger.reassign_account.return_value = (0, 0, [])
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
        ledger.reassign_account.return_value = (3, 1, [])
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

    def test_one_sided_failure_escalates_split_risk_to_error(self, caplog) -> None:
        """Merge-gate C: exactly one side failing leaves cash and positions
        under DIFFERENT realness prefixes until the next successful cycle —
        that is louder than either individual warning."""
        rec, _client, _ledger, balances = _reconciler(is_paper=True)
        balances.reassign_account.side_effect = RuntimeError("pg blip")
        with caplog.at_level(logging.ERROR, logger="sibyl.positions.reconcilers.alpaca"):
            result = rec.reconcile()
        errs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("SPLIT" in m for m in errs)
        # The result-level error is kept too — self-heal, never skip.
        assert any("balance adoption" in e for e in result.errors)

    def test_one_sided_positions_failure_also_escalates(self, caplog) -> None:
        rec, _client, ledger, _balances = _reconciler(is_paper=True)
        ledger.reassign_account.side_effect = RuntimeError("pg blip")
        with caplog.at_level(logging.ERROR, logger="sibyl.positions.reconcilers.alpaca"):
            rec.reconcile()
        errs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("SPLIT" in m for m in errs)

    def test_both_sides_failing_is_not_a_split(self, caplog) -> None:
        """Both sides down = the whole cycle failed coherently (PG outage) —
        two warnings + result.errors, but no SPLIT escalation (the tiers
        moved together: not at all)."""
        rec, _client, ledger, balances = _reconciler(is_paper=True)
        ledger.reassign_account.side_effect = RuntimeError("pg down")
        balances.reassign_account.side_effect = RuntimeError("pg down")
        with caplog.at_level(logging.ERROR, logger="sibyl.positions.reconcilers.alpaca"):
            rec.reconcile()
        assert not [r for r in caplog.records if r.levelno == logging.ERROR]


# ── flip-back after collision (merge-gate B, wiring level) ────────────────


class _FakeLedger:
    """Contract mirror of PositionsLedger.reassign_account over an in-memory
    dict keyed (account, contract_id, side) -> {qty, basis}: scar-delete under
    both accounts, then guarded move, then collision zero. The SQL statements
    themselves are pinned in test_ledger.py (mocked cursor); real-PG execution
    of the same contract was verified via the throwaway-PG harness
    (scratchpad/verify_reassign.py — integration-test port is backlog)."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, int]] = {}

    def seed(self, account: str, contract_id: str, side: str, qty: int, basis: int) -> None:
        self.rows[(account, contract_id, side)] = {"qty": qty, "basis": basis}

    def reassign_account(
        self, *, old_account: str, new_account: str
    ) -> tuple[int, int, list[tuple[int, int, str, str]]]:
        if old_account == new_account:
            return (0, 0, [])
        # Step 0 — scar hygiene: all-zero rows under EITHER account carry no
        # money and would only poison the move guard on a flip-back.
        for k in [
            k
            for k, v in self.rows.items()
            if k[0] in (old_account, new_account) and v["qty"] == 0 and v["basis"] == 0
        ]:
            del self.rows[k]
        moved = 0
        for k in [k for k in self.rows if k[0] == old_account]:
            tgt = (new_account, k[1], k[2])
            if tgt in self.rows:
                continue  # collision — handled below, never merged
            self.rows[tgt] = self.rows.pop(k)
            moved += 1
        closed = 0
        for k in [
            k for k, v in self.rows.items() if k[0] == old_account and (v["qty"] or v["basis"])
        ]:
            self.rows[k] = {"qty": 0, "basis": 0}
            closed += 1
        return (moved, closed, [])  # no row here carries an absent_at_broker stamp

    # Adoption runs only when the legacy label holds rows (#2508).
    def has_rows(self, *, account: str) -> bool:
        return any(k[0] == account for k in self.rows)

    # The absent-at-broker pass (#2508) reads the account's open rows before the
    # fetch. These cycles fetch an EMPTY snapshot, so the pass may only stamp.
    def snapshot(self, *, account: str, open_only: bool = True) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                id=0, domain="equities", account=a, broker="alpaca", contract_id=c, side=s,
                local_qty=v["qty"], local_basis_cents=v["basis"], broker_qty=v["qty"],
                broker_basis_cents=v["basis"], broker_reconciled_ts=None, mark_cents=None,
                extras={}, version=1,
            )
            for (a, c, s), v in self.rows.items()
            if a == account and (v["qty"] > 0 or not open_only)
        ]  # fmt: skip

    def merge_extras(self, **kw: object) -> bool:
        self.stamped = [*getattr(self, "stamped", []), kw]
        return True


class TestFlipBackAfterCollision:
    LIVE = "live:equities-alpaca"
    BP = "broker-paper:equities-alpaca"

    def _cycle(self, ledger: _FakeLedger, *, is_paper: bool) -> None:
        client = MagicMock()
        client.is_paper = is_paper
        client.get_positions = AsyncMock(return_value=[])
        serve_snapshots(client)
        balances = MagicMock()
        balances.reassign_account.return_value = (0, 0)
        rec = AlpacaReconciler(client=client, ledger=ledger, balances=balances)
        result = rec.reconcile()
        assert result.errors == []

    def test_real_rows_move_intact_after_a_collision_scar(self) -> None:
        """The confirmed data-mangling path, end to end: cycle 1 (paper)
        collides on AAPL and zeroes the legacy live row (scar); cycle 2
        (flip back to live) must MOVE the real broker-paper rows — with
        their money intact — not zero them against the scar."""
        led = _FakeLedger()
        # Pre-rename era: real rows written under the hardcoded live: label.
        led.seed(self.LIVE, "AAPL", "BUY", 5, 92500)
        led.seed(self.LIVE, "MSFT", "BUY", 3, 126000)
        # A same-key row already exists under broker-paper: → AAPL collides.
        led.seed(self.BP, "AAPL", "BUY", 5, 92500)

        self._cycle(led, is_paper=True)
        # MSFT moved; AAPL collided → legacy live AAPL is now a $0 scar.
        assert led.rows[(self.BP, "MSFT", "BUY")] == {"qty": 3, "basis": 126000}
        assert led.rows[(self.LIVE, "AAPL", "BUY")] == {"qty": 0, "basis": 0}

        self._cycle(led, is_paper=False)
        # Flip-back: the scar under live: must NOT block the move — the real
        # AAPL row lands under live: with its money intact, and nothing
        # non-zero was destroyed anywhere.
        assert led.rows[(self.LIVE, "AAPL", "BUY")] == {"qty": 5, "basis": 92500}
        assert led.rows[(self.LIVE, "MSFT", "BUY")] == {"qty": 3, "basis": 126000}
        assert not [k for k in led.rows if k[0] == self.BP]
        assert all(v["qty"] or v["basis"] for v in led.rows.values())
