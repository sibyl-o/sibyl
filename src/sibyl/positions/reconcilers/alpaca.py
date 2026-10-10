"""AlpacaReconciler — pull live Alpaca positions into positions_ledger.

Wraps :class:`sibyl.exchanges.alpaca.client.AlpacaClient` and writes both
``local_*`` and ``broker_*`` columns. Once Phase 1.6 lands and the
trade emitter writes ``local_*`` directly, this reconciler shrinks to
broker-side-only.

Domain routing: the reconciler reads ``pos.domain`` (populated by
:meth:`AlpacaClient.get_positions` from Alpaca's per-position
``asset_class``: ``us_equity`` → ``equities``, ``us_option`` →
``options``, ``crypto`` → ``crypto``) so options positions held at
Alpaca surface in the ledger as ``domain="options"`` and become visible
to the dashboard's per-domain views. The raw asset_class string also
flows through ``extras["asset_class"]`` for downstream OCaml-DX
consumers (Greeks, deep hedger). If a Position lacks a domain (legacy
mocks, paper fixtures), falls back to ``"equities"`` for backward compat.

Auth: ``ALPACA_API_KEY`` + ``ALPACA_SECRET_KEY`` from the environment.
The reconciler does NOT raise on credential or network failure — errors
are accumulated in :class:`ReconcilerResult.errors` so a runner can
keep going.

Account label: derived from ``AlpacaClient.is_paper`` — ``"live:equities-alpaca"``
when the broker is in live mode, ``"broker-paper:equities-alpaca"`` when it's
paper. This is a REALNESS claim (whether the money is real), not a
broker-identity claim, so it must never be a hardcoded constant: nav.py folds
``live:*`` cash/positions into "real capital" for the dashboard. Override via
the constructor ``account=`` kwarg if you want a custom label or to run
multiple accounts.

Legacy adoption: because writes target the composite keys ``(account,
contract_id, side)`` / ``(account, broker)``, rows written under the OTHER
canonical prefix (e.g. pre-rename ``live:`` rows on a paper broker) would be
frozen forever. ``reconcile()`` starts with an idempotent adoption step that
re-keys them to the current resolved account (collisions are closed, never
merged — see :meth:`PositionsLedger.reassign_account`). The positions re-key
runs only when the legacy label holds rows, and a ``--dry-run`` adopts nothing
(#2508: its scar DELETE must not run on every cycle against closed rows).

``--dry-run`` (``absent_policy.write=False``) writes nothing to the ledger: no
adoption, and the reported positions are counted, never refreshed. A dry run that
refreshed them while legacy rows awaited adoption created duplicates under the new
label, which the next real run then collision-closed (#2508 round 2). When legacy
rows await adoption the dry run says so: a real run adopts them first, so its
counts can differ from the dry run's.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sibyl.markets.base import PositionsSnapshot
from sibyl.positions.ledger import PositionsLedger
from sibyl.positions.reconcilers.base import (
    ABSENT_REASON,
    CashReadError,
    Reconciler,
    ReconcilerResult,
    require_snapshot,
)

logger = logging.getLogger(__name__)

# The two labels the realness-derived resolver can produce. Rows found under
# the OTHER one are legacy (written before a prefix flip) and get adopted
# (re-keyed) at the start of every reconcile. An explicit custom ``account=``
# override is not in this tuple, so it opts out of adoption entirely.
_CANONICAL_ACCOUNTS = ("live:equities-alpaca", "broker-paper:equities-alpaca")


class AlpacaReconciler(Reconciler):
    name = "alpaca"
    dry_run_read_only = True

    def __init__(
        self,
        *,
        client: Any | None = None,
        ledger: PositionsLedger | None = None,
        balances: Any | None = None,
        account: str | None = None,
    ) -> None:
        # client is `Any` so tests can pass a MagicMock without dragging the
        # full AlpacaClient + httpx import path into the test surface.
        self._client = client
        self._ledger = ledger or PositionsLedger()
        # BalancesLedger for the cash side of legacy adoption — `Any` for the
        # same MagicMock reason; None → built lazily on first adoption.
        self._balances = balances
        # 2026-07-17 review RC-1: the prefix is a REALNESS claim, not a
        # broker-exists claim. It used to be the constant "live:", so a paper
        # Alpaca account was folded into nav.py's live_cash and rendered as
        # "real capital". Derive it. `account=` stays an explicit override.
        self.account = account if account is not None else self._resolve_account()

    def _resolve_account(self) -> str:
        """``broker-paper:`` when the broker is in paper mode, else ``live:``.

        Fail SAFE: if realness cannot be determined, claim paper. Overstating
        simulated money is recoverable; overstating real money is not.

        Called eagerly from ``__init__`` (not lazily on first reconcile), so
        for the no-client-passed production path this is also where
        ``AlpacaClient`` construction now happens. That's safe:
        ``AlpacaClient.__init__`` only sets up a lazy ``httpx.AsyncClient``
        (opened on first actual request) — no network I/O at construction —
        and ``AlpacaAuth.from_env()`` only reads env vars, raising
        ``ValueError`` (not a network error) on missing credentials. Both
        failure modes are caught below.
        """
        try:
            is_paper = bool(self._get_client().is_paper)
        except Exception as exc:  # noqa: BLE001 — never block reconcile on this
            logger.warning(
                "alpaca: could not determine paper/live mode (%s) — "
                "assuming broker-paper (fail-safe)",
                exc,
            )
            is_paper = True
        return ("broker-paper:" if is_paper else "live:") + "equities-alpaca"

    # ── client lazy-build ──────────────────────────────────────────────

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        # Lazy import — avoids dragging httpx / Alpaca SDK into modules that
        # don't reconcile with Alpaca. AlpacaClient takes an explicit
        # AlpacaAuth (no factory on the client itself), so build the auth
        # from env first.
        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient

        self._client = AlpacaClient(auth=AlpacaAuth.from_env())
        return self._client

    # ── legacy-prefix adoption (2026-07-17 RC-1 follow-up) ─────────────

    def _adopt_legacy_rows(self, result: ReconcilerResult) -> None:
        """Re-key ledger/balance rows stranded under the OTHER realness prefix.

        The account label used to be the hardcoded ``live:equities-alpaca``;
        now it derives from ``is_paper``. Every write targets the composite
        keys ``(account, contract_id, side)`` / ``(account, broker)`` — so
        after the label flips, rows under the old label would never be
        touched again: frozen forever, with nav.py's ``live:`` fold counting
        a paper broker's rows as real capital indefinitely. Adoption re-keys
        them to the CURRENT resolved account.

        Symmetric (a future paper→live flip self-heals the same way) and
        idempotent (steady state = nothing moved, nothing logged). Runs only
        when ``self.account`` is one of the two canonical derived labels — an
        explicit custom ``account=`` override must never attract foreign rows.
        The positions side calls ``reassign_account`` only when the legacy label
        holds rows (``has_rows``); the balances side is unchanged.
        """
        if self.account not in _CANONICAL_ACCOUNTS:
            return
        legacy = next(a for a in _CANONICAL_ACCOUNTS if a != self.account)

        pos_failed = False
        try:
            # Only when something sits under the legacy label (#2508): the
            # re-key's scar DELETE runs inside reassign_account, and a steady
            # state with nothing to adopt has no reason to run it.
            moved, closed, held = (
                self._ledger.reassign_account(old_account=legacy, new_account=self.account)
                if self._ledger.has_rows(account=legacy)
                else (0, 0, [])
            )
            if moved or closed:
                logger.info(
                    "alpaca: adopted %d legacy position row(s) %s -> %s (%d collision(s) closed)",
                    moved,
                    legacy,
                    self.account,
                    closed,
                )
            # A held collision needs the operator (#2508 round 3): a run error, so the
            # run exits non-zero, the webhook fires, and the absent pass judges nothing.
            for legacy_id, target_id, contract_id, side in held:
                result.errors.append(
                    f"legacy account adoption held {contract_id}/{side}: legacy row "
                    f"id={legacy_id} under {legacy} is open and target row id={target_id} "
                    f"under {self.account} carries an absent_at_broker stamp; the operator "
                    "resolves it"
                )
        except Exception as exc:  # noqa: BLE001 — adoption must never block reconcile
            pos_failed = True
            msg = f"legacy account adoption {legacy} -> {self.account} failed: {exc}"
            logger.warning("alpaca reconciler: %s", msg)
            result.errors.append(msg)

        # Cash side (broker_balances).
        bal_failed = False
        try:
            balances = self._balances
            if balances is None:
                from sibyl.positions.balances import BalancesLedger

                balances = self._balances = BalancesLedger()
            b_moved, b_closed = balances.reassign_account(
                old_account=legacy, new_account=self.account
            )
            if b_moved or b_closed:
                logger.info(
                    "alpaca: adopted %d legacy balance row(s) %s -> %s (%d collision(s) zeroed)",
                    b_moved,
                    legacy,
                    self.account,
                    b_closed,
                )
        except Exception as exc:  # noqa: BLE001 — adoption must never block reconcile
            # Loud like the positions side (panel review 2026-07-17): the
            # balance row is the BIG number — a stranded legacy live: cash
            # reading keeps being folded into nav.py's real-capital tier until
            # adoption succeeds, which is exactly the bug this remediation
            # exists to fix. A debug-swallow hid that. Adoption is idempotent,
            # so a transient failure self-heals next cycle — but loudly.
            bal_failed = True
            msg = f"legacy balance adoption {legacy} -> {self.account} failed: {exc}"
            logger.warning("alpaca reconciler: %s", msg)
            result.errors.append(msg)

        # Merge-gate C (2026-07-17): exactly ONE side failing means cash and
        # positions now sit under DIFFERENT realness prefixes — a partial
        # adoption is worse than none (a coherent both-sides failure simply
        # retries next cycle). Error-level, over and above the per-side
        # warnings + result.errors. No skip — idempotent adoption self-heals.
        if pos_failed != bal_failed:
            failed_side = "position" if pos_failed else "balance"
            logger.error(
                "alpaca: %s-side adoption failed while the other side "
                "succeeded — realness tiers may be SPLIT (cash vs positions) "
                "until the next successful cycle",
                failed_side,
            )

    def _report_pending_adoption(self) -> None:
        """Under ``--dry-run``: say when legacy rows await adoption (read only)."""
        if self.account not in _CANONICAL_ACCOUNTS:
            return
        legacy = next(a for a in _CANONICAL_ACCOUNTS if a != self.account)
        try:
            pending = self._ledger.has_rows(account=legacy)
        except Exception as exc:  # noqa: BLE001 — a report must not fail the dry run
            logger.warning("alpaca: dry run: could not read the legacy label %s: %s", legacy, exc)
            return
        if pending:
            logger.warning(
                "alpaca: dry run: rows under the legacy label %s await adoption into %s; "
                "a real run adopts them first, so its counts can differ from this dry run's",
                legacy,
                self.account,
            )

    # ── reconcile ──────────────────────────────────────────────────────

    def cash_balances(self) -> list[tuple[str, str, int]]:
        """Alpaca's ``cash`` for the cash row, never its ``equity`` (#2509 M3, live-02).

        Equity already holds the positions, and nav.py adds this account's position
        values from the positions ledger, so equity here counted them twice.

        Raises :class:`CashReadError` naming the account when the read fails or its
        body carries no cash amount (``AlpacaClient.get_account`` refuses it): the cash
        pass then writes nothing, so the last good row stays, and records a run error.
        The lenient parse used to turn a null, missing or invalid ``cash`` into a
        written $0 row (#2509 round 1).
        """
        try:
            account = self.fetch_account()
        except Exception as exc:  # noqa: BLE001 — the one error the cash pass records
            raise CashReadError(self.account, f"{type(exc).__name__}: {exc}") from exc
        return [(self.account, "alpaca", int(account.cash_cents))]

    def fetch_account(self) -> Any:
        """ONE ``GET /v2/account`` read (an ``AlpacaAccount``). Raises on failure."""
        return asyncio.run(self._get_client().get_account())

    def fetch_snapshot(self) -> PositionsSnapshot:
        """ONE broker read: every position Alpaca reports. Raises on failure.

        ``GET /v2/positions`` is unpaginated: one body lists every open
        position. A holding that rounds below one share is not a position
        (int quantity) and comes back in ``dropped``, never silently omitted.
        The client turns a body that is not a list (a 204, an empty body, an
        object) into an empty snapshot: the one
        :class:`~sibyl.positions.reconcilers.base.AbsentPolicy` guards.
        """
        return require_snapshot(asyncio.run(self._get_client().get_positions_snapshot()))

    def reconcile(self) -> ReconcilerResult:
        from datetime import UTC, datetime

        result = self._start_result()
        broker_ts = result.started_at

        # Adopt rows stranded under the other realness prefix FIRST — even a
        # broker-down cycle heals the ledger (adoption needs only PG). A dry run
        # writes nothing, adoption included (#2508).
        if self.absent_policy.write:
            self._adopt_legacy_rows(result)
        else:
            self._report_pending_adoption()

        try:
            self._get_client()
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"alpaca client init failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        before = self._open_rows_before_fetch(self._ledger, result, account=self.account)
        try:
            snapshot = self.fetch_snapshot()
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"alpaca get_positions failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        seen = self._seen_with_dropped(snapshot, result, account=self.account)
        open_keys = {(p.contract_id, p.side) for p in before or ()}
        for pos in snapshot.positions:
            result.rows_seen += 1
            try:
                # Side enum is StrEnum with lowercase values; ledger wants upper.
                side_str = (
                    pos.side.value.upper() if hasattr(pos.side, "value") else str(pos.side).upper()
                )
                seen.add((pos.contract_id, side_str))
                if not self.absent_policy.write:
                    # --dry-run writes nothing to the ledger (#2508 round 2): count
                    # what a real run would refresh, and refresh nothing.
                    if (pos.contract_id, side_str) in open_keys:
                        result.rows_would_update += 1
                    else:
                        result.rows_would_insert += 1
                    continue
                qty = int(pos.quantity)
                # Apply the contract multiplier (options ×100) so an option's
                # basis isn't understated 100× vs IBKR for the same economic
                # position (audit H10). Equities/crypto are ×1.
                multiplier = int(getattr(pos, "multiplier", 1) or 1)
                basis_cents = int(pos.avg_entry_cents) * qty * multiplier

                # Domain comes from AlpacaClient.get_positions(), which maps
                # Alpaca's ``asset_class`` ("us_equity"/"us_option"/"crypto")
                # to Sibyl's domain. Legacy callers without a string domain
                # (or duck-typed test mocks) fall back to "equities" — the
                # historical hardcoded value, preserving backward compat.
                raw_domain = getattr(pos, "domain", None)
                pos_domain = (
                    raw_domain if isinstance(raw_domain, str) and raw_domain else "equities"
                )
                # asset_class flows through extras for downstream OCaml-DX
                # consumers (Greeks library, deep hedger) and the Festina
                # portfolio gates that need to distinguish equities from
                # options exposures even within the same domain.
                raw_asset_class = getattr(pos, "asset_class", None)
                asset_class = (
                    raw_asset_class if isinstance(raw_asset_class, str) and raw_asset_class else ""
                )

                self._ledger.upsert(
                    domain=pos_domain,
                    account=self.account,
                    broker="alpaca",
                    contract_id=pos.contract_id,
                    side=side_str,
                    local_qty=qty,
                    local_basis_cents=basis_cents,
                    source=self.name,
                    extras={
                        "avg_entry_cents": int(pos.avg_entry_cents),
                        "asset_class": asset_class,
                        # reported again: clear a stamp an earlier run left (#2508)
                        ABSENT_REASON: None,
                    },
                )
                updated = self._ledger.apply_broker_truth(
                    account=self.account,
                    contract_id=pos.contract_id,
                    side=side_str,
                    broker_qty=qty,
                    broker_basis_cents=basis_cents,
                    ts=broker_ts,
                )
                # Mark-to-market (audit C1): Alpaca's positions API returns the
                # live per-unit mid (current_price_cents); store it × multiplier
                # so market_value = mark × qty matches the multiplier-scaled basis.
                # Fail-soft — no price → leave the row unmarked (NULL).
                if pos.current_price_cents is not None:
                    self._ledger.apply_mark(
                        account=self.account,
                        contract_id=pos.contract_id,
                        side=side_str,
                        mark_cents=int(pos.current_price_cents) * multiplier,
                        ts=broker_ts,
                    )
                if updated:
                    result.rows_updated += 1
                else:
                    result.rows_inserted += 1
            except Exception as exc:  # noqa: BLE001
                msg = f"{self.account}:{pos.contract_id} failed: {exc}"
                logger.warning("alpaca reconciler: %s", msg)
                result.errors.append(msg)

        self._reconcile_absent(
            self._ledger, result, account=self.account, seen=seen, ts=broker_ts, before=before
        )
        result.finished_at = datetime.now(UTC)
        return result
