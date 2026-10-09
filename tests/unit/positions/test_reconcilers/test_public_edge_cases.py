"""Edge-case tests for PublicReconciler (AD-12 / #594).

Complements ``test_public.py`` with the three behaviours most likely to regress
silently:

* the option multiplier falling back ``None → 1`` (a ``None`` multiplier must
  not zero out basis/mark via ``int(None)``);
* per-position failure isolation (one malformed position must not abort the
  rest of the batch);
* the ``domain`` defaulting to ``"equities"`` when the broker omits it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.markets.base import Position as BrokerPosition
from sibyl.markets.base import Side
from sibyl.positions.reconcilers.public import PublicReconciler
from unit.positions.test_reconcilers._broker_snapshots import serve_snapshots


@pytest.fixture
def fake_ledger() -> MagicMock:
    led = MagicMock()
    led.upsert.return_value = 0  # 0 = inserted, truthy = updated
    led.apply_broker_truth.return_value = True
    return led


def _client(positions: list) -> MagicMock:
    cli = MagicMock()
    cli.get_positions = AsyncMock(return_value=positions)
    serve_snapshots(cli)
    return cli


def _raw_position(
    *,
    contract_id: str = "AAPL",
    side=Side.BUY,
    quantity: int = 3,
    avg_entry_cents: int = 15000,
    domain=None,
    asset_class=None,
    multiplier=None,
    current_price_cents=None,
):
    """Duck-typed position whose optional attrs can be ``None``/missing.

    A real ``BrokerPosition`` dataclass coerces ``multiplier``/``domain`` to
    their defaults, which would hide the reconciler's own fallbacks. A
    MagicMock with explicit attribute values lets us drive ``None`` straight
    into ``getattr(pos, ...)``.
    """
    p = MagicMock()
    p.contract_id = contract_id
    p.side = side
    p.quantity = quantity
    p.avg_entry_cents = avg_entry_cents
    p.domain = domain
    p.asset_class = asset_class
    p.multiplier = multiplier
    p.current_price_cents = current_price_cents
    return p


class TestMultiplierFallback:
    """``multiplier`` of ``None`` must coerce to 1, not crash or zero basis."""

    def test_none_multiplier_falls_back_to_one_on_basis(self, fake_ledger) -> None:
        pos = _raw_position(quantity=3, avg_entry_cents=15000, multiplier=None)
        PublicReconciler(client=_client([pos]), ledger=fake_ledger).reconcile()
        kw = fake_ledger.upsert.call_args.kwargs
        # 15000¢ × 3 × 1 — the `or 1` guard saves the row.
        assert kw["local_basis_cents"] == 15000 * 3

    def test_none_multiplier_falls_back_to_one_on_mark(self, fake_ledger) -> None:
        pos = _raw_position(multiplier=None, current_price_cents=16000)
        PublicReconciler(client=_client([pos]), ledger=fake_ledger).reconcile()
        assert fake_ledger.apply_mark.call_args.kwargs["mark_cents"] == 16000

    def test_missing_multiplier_attr_falls_back_to_one(self, fake_ledger) -> None:
        # An object lacking `multiplier` entirely (getattr default kicks in).
        eq = BrokerPosition(
            contract_id="MSFT",
            side=Side.BUY,
            quantity=5,
            avg_entry_cents=42000,
            domain="equities",
            asset_class="us_equity",
            current_price_cents=43000,
        )
        del eq.multiplier
        PublicReconciler(client=_client([eq]), ledger=fake_ledger).reconcile()
        kw = fake_ledger.upsert.call_args.kwargs
        assert kw["local_basis_cents"] == 42000 * 5
        assert fake_ledger.apply_mark.call_args.kwargs["mark_cents"] == 43000


class TestPartialFailureIsolation:
    """One bad position is recorded as an error but does not block the others."""

    def test_one_bad_position_does_not_block_others(self, fake_ledger) -> None:
        good_a = _raw_position(contract_id="AAPL", avg_entry_cents=15000, quantity=3)
        bad = _raw_position(contract_id="BADX", avg_entry_cents=10000, quantity=1)
        good_b = _raw_position(contract_id="MSFT", avg_entry_cents=42000, quantity=5)

        # The middle row's upsert raises; the surrounding rows still write.
        fake_ledger.upsert.side_effect = [0, RuntimeError("db down"), 0]

        res = PublicReconciler(
            client=_client([good_a, bad, good_b]), ledger=fake_ledger
        ).reconcile()

        assert res.rows_seen == 3
        assert fake_ledger.upsert.call_count == 3  # all three attempted
        assert len(res.errors) == 1
        assert "BADX" in res.errors[0]
        # Two good rows still recorded (apply_broker_truth → True ⇒ updated).
        assert res.rows_updated == 2
        assert res.ok is False

    def test_failure_is_attributed_to_the_offending_contract(self, fake_ledger) -> None:
        bad = _raw_position(contract_id="EXPLODE", avg_entry_cents=999)
        fake_ledger.upsert.side_effect = RuntimeError("boom")
        res = PublicReconciler(client=_client([bad]), ledger=fake_ledger).reconcile()
        assert len(res.errors) == 1
        assert "live:public:EXPLODE" in res.errors[0]
        assert "boom" in res.errors[0]


class TestDomainDefault:
    """Domain defaults to ``equities`` when the broker omits/blanks it."""

    @pytest.mark.parametrize("raw_domain", [None, "", 123])
    def test_missing_or_blank_domain_defaults_to_equities(self, fake_ledger, raw_domain) -> None:
        pos = _raw_position(domain=raw_domain)
        PublicReconciler(client=_client([pos]), ledger=fake_ledger).reconcile()
        assert fake_ledger.upsert.call_args.kwargs["domain"] == "equities"

    def test_explicit_domain_is_preserved(self, fake_ledger) -> None:
        pos = _raw_position(domain="crypto")
        PublicReconciler(client=_client([pos]), ledger=fake_ledger).reconcile()
        assert fake_ledger.upsert.call_args.kwargs["domain"] == "crypto"
