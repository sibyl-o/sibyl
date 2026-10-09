"""#2508 / plan M1: the broker reconcilers close rows a COMPLETE broker snapshot omits.

Before this, no reconciler closed a ledger row the broker had stopped reporting, so
the row stayed open at its last mark and was summed into NAV: SKHYV (the pre-rename
ticker of SKHY) double-counted $3,442.80 of REAL capital on live:public, and 42
expired broker-paper options still carried $69,973.00.

The fixtures are recorded: the live:public and broker-paper ledger rows were read
from gmk PG at 2026-10-09T17:00Z, and the broker side is the client output those
rows were written from (see each fixture's ``_source``). No broker is called.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.civil import Basis, civil_day
from sibyl.markets.base import Position as BrokerPosition
from sibyl.markets.base import Side
from sibyl.positions.ledger import VALID_BROKERS, VALID_SIDES, Position
from sibyl.positions.reconcilers.base import ABSENT_REASON, AbsentPolicy
from sibyl.positions.reconcilers.paper import PaperStateReconciler
from sibyl.positions.reconcilers.public import PublicReconciler

FIXTURES = Path(__file__).parent / "fixtures"
ARMED = AbsentPolicy(write=True, close=True)


# ── an in-memory positions_ledger with the real write semantics ─────────────


class FakeLedger:
    """The four writes the reconcilers use plus ``snapshot``, on real ``Position`` rows.

    ``extras`` merges like the JSONB ``||`` in ``PositionsLedger.upsert`` (top-level
    keys, the right side wins). Validation mirrors the real methods.
    """

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], Position] = {}
        self.writes: list[str] = []
        self._next_id = 9_000_000

    def seed(self, account: str, broker: str, row: dict[str, Any]) -> None:
        extras = {"avg_entry_cents": row["avg_entry_cents"]}
        extras["asset_class"] = row.get("asset_class", "us_equity")
        ts = datetime.fromisoformat(row["broker_reconciled_ts"])
        self.rows[(account, row["contract_id"], row["side"])] = Position(
            id=row["id"],
            domain=row.get("domain", "equities"),
            account=account,
            broker=broker,
            contract_id=row["contract_id"],
            side=row["side"],
            local_qty=row["local_qty"],
            local_basis_cents=row["local_basis_cents"],
            local_updated_ts=ts,
            local_source=broker,
            broker_qty=row["local_qty"],
            broker_basis_cents=row["local_basis_cents"],
            broker_reconciled_ts=ts,
            drift_qty=0,
            drift_cents=0,
            version=1,
            extras=extras,
            mark_cents=row["mark_cents"],
            mark_ts=ts,
        )

    def upsert(self, *, domain, account, broker, contract_id, side, local_qty,
               local_basis_cents, source, extras=None, expected_version=None):  # fmt: skip
        assert broker in VALID_BROKERS and side in VALID_SIDES and local_qty >= 0 and source
        self.writes.append(f"upsert {account}:{contract_id}:{side} qty={local_qty}")
        key = (account, contract_id, side)
        row = self.rows.get(key)
        if row is None:
            self._next_id += 1
            row = Position(
                id=self._next_id, domain=domain, account=account, broker=broker,
                contract_id=contract_id, side=side, local_qty=local_qty,
                local_basis_cents=local_basis_cents, local_updated_ts=datetime.now(UTC),
                local_source=source, broker_qty=None, broker_basis_cents=None,
                broker_reconciled_ts=None, drift_qty=0, drift_cents=0, version=0,
            )  # fmt: skip
            self.rows[key] = row
        row.local_qty = local_qty
        row.local_basis_cents = local_basis_cents
        row.local_source = source
        row.extras = {**row.extras, **(extras or {})}
        row.version += 1
        return row.version

    def apply_broker_truth(self, *, account, contract_id, side, broker_qty,
                           broker_basis_cents, ts=None):  # fmt: skip
        assert side in VALID_SIDES and broker_qty >= 0
        row = self.rows.get((account, contract_id, side))
        if row is None:
            return False
        self.writes.append(f"broker {account}:{contract_id}:{side} qty={broker_qty}")
        row.broker_qty, row.broker_basis_cents, row.broker_reconciled_ts = (
            broker_qty,
            broker_basis_cents,
            ts,
        )
        return True

    def apply_mark(self, *, account, contract_id, side, mark_cents, ts=None):
        row = self.rows.get((account, contract_id, side))
        if row is None:
            return False
        self.writes.append(f"mark {account}:{contract_id}:{side}")
        row.mark_cents, row.mark_ts = int(mark_cents), ts
        return True

    def merge_extras(self, *, account, contract_id, side, extras):
        row = self.rows.get((account, contract_id, side))
        if row is None:
            return False
        self.writes.append(f"extras {account}:{contract_id}:{side}")
        row.extras = {**row.extras, **extras}
        row.version += 1
        return True

    def snapshot(self, *, domain=None, account=None, open_only=True):
        return [
            r
            for r in self.rows.values()
            if (account is None or r.account == account)
            and (domain is None or r.domain == domain)
            and (not open_only or r.local_qty > 0 or (r.broker_qty or 0) > 0)
        ]

    def reassign_account(self, *, old_account, new_account):
        return (0, 0)

    def row(self, account: str, contract_id: str, side: str = "BUY") -> Position:
        return self.rows[(account, contract_id, side)]


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


def _public_world() -> tuple[FakeLedger, list[BrokerPosition], dict[str, Any]]:
    """The recorded live:public ledger, and Public's 12-position answer without SKHYV."""
    fx = _load("public_live_2026-10-09.json")
    ledger = FakeLedger()
    broker: list[BrokerPosition] = []
    for row in fx["ledger"]:
        ledger.seed(fx["account"], "public", row)
        if row["contract_id"] in fx["broker_omits"]:
            continue
        # sdk_position_to_sibyl's output shape (public/schemas.py).
        broker.append(
            BrokerPosition(
                contract_id=row["contract_id"],
                side=Side.BUY,
                quantity=row["local_qty"],
                avg_entry_cents=row["avg_entry_cents"],
                domain="equities",
                asset_class="us_equity",
                current_price_cents=row["mark_cents"],
            )
        )
    return ledger, broker, fx


def _public(ledger: FakeLedger, *, returns=None, raises=None, policy=ARMED) -> PublicReconciler:
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=returns, side_effect=raises)
    rec = PublicReconciler(client=client, ledger=ledger)  # type: ignore[arg-type]
    rec.absent_policy = policy
    return rec


def _live_value(monkeypatch, ledger: FakeLedger) -> int:
    """What nav.py folds into 'Live NAV · real capital' for these rows."""
    from sibyl.positions import nav

    class NoBalances:
        def snapshot(self):
            return []

    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", lambda: ledger)
    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", NoBalances)
    return nav._live_aggregates()[1]


# ── red-first: the SKHYV ghost ──────────────────────────────────────────────


def test_a_recorded_public_payload_without_skhyv_closes_it_and_live_value_is_the_broker_sum(
    monkeypatch,
):
    ledger, broker, fx = _public_world()
    # The ledger as gmk read it: 13 rows, 2671386 cents (PG sum at 17:00Z).
    assert _live_value(monkeypatch, ledger) == 2_671_386

    result = _public(ledger, returns=broker).reconcile()

    ghost = ledger.row("live:public", "SKHYV")
    assert (ghost.local_qty, ghost.broker_qty) == (0, 0)
    assert (ghost.local_basis_cents, ghost.broker_basis_cents) == (0, 0)
    stamp = ghost.extras[ABSENT_REASON]
    assert stamp["reason"] == ABSENT_REASON and stamp["closed_at"]
    assert (stamp["prev_local_qty"], stamp["prev_local_basis_cents"]) == (20, 336_000)
    assert stamp["last_seen_at_broker"] == "2026-07-11T06:18:33.632905+00:00"
    assert ghost.mark_cents == 17_214  # the last-known mark is kept, never rewritten
    assert ghost.id == 1_280_648  # closed in place: never deleted
    assert result.rows_orphaned == 1
    (entry,) = result.absent
    assert entry["contract_id"] == "SKHYV" and entry["action"] == "closed"
    assert entry["id"] == 1_280_648 and entry["value_cents"] == 344_280
    assert "expired" not in entry  # an equity has no expiry to judge
    # live value is now exactly the sum over the 12 rows the broker reports
    broker_sum = sum(p.current_price_cents * p.quantity for p in broker)  # type: ignore[operator]
    assert broker_sum == 2_327_106
    assert _live_value(monkeypatch, ledger) == broker_sum
    assert len(ledger.snapshot(account="live:public")) == len(broker) == 12


def test_a_failed_public_fetch_closes_nothing():
    """Must-fail control: no snapshot, no close."""
    ledger, _, _ = _public_world()
    result = _public(ledger, raises=RuntimeError("public get_portfolio 503")).reconcile()
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert len(ledger.snapshot(account="live:public")) == 13
    assert result.rows_orphaned == 0 and result.absent == []
    assert ledger.writes == []
    assert not result.ok


def test_a_partial_reconcile_closes_nothing():
    """One row's write failed: the run is not a complete picture, so nothing closes."""
    ledger, broker, _ = _public_world()
    real_upsert = ledger.upsert

    def flaky(**kw):
        if kw["contract_id"] == "MU":
            raise RuntimeError("PG write timeout")
        return real_upsert(**kw)

    ledger.upsert = flaky  # type: ignore[method-assign]
    result = _public(ledger, returns=broker).reconcile()
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert result.rows_orphaned == 0 and result.absent == []
    assert len(result.errors) == 1


# ── the empty snapshot: an error path and a flat account look the same ──────


def test_an_empty_snapshot_closes_nothing_without_the_operators_confirmation():
    ledger, _, _ = _public_world()
    result = _public(ledger, returns=[]).reconcile()
    assert len(ledger.snapshot(account="live:public")) == 13
    assert all(r.local_qty > 0 for r in ledger.rows.values())
    assert {e["action"] for e in result.absent} == {"refused_empty"}
    assert result.rows_orphaned == 13
    # stamped, so the page and the operator can see why nothing closed
    assert ledger.row("live:public", "SKHY").extras[ABSENT_REASON]["refused"] == "empty_snapshot"


def test_an_empty_snapshot_the_operator_confirmed_closes_the_account():
    ledger, _, _ = _public_world()
    policy = AbsentPolicy(write=True, close=True, confirm_empty=frozenset({"live:public"}))
    result = _public(ledger, returns=[], policy=policy).reconcile()
    assert ledger.snapshot(account="live:public") == []
    assert {e["action"] for e in result.absent} == {"closed"}


def test_confirming_another_account_does_not_unlock_this_one():
    """Must-survive control for the confirmation: it is per account."""
    ledger, _, _ = _public_world()
    policy = AbsentPolicy(write=True, close=True, confirm_empty=frozenset({"live:other"}))
    _public(ledger, returns=[], policy=policy).reconcile()
    assert len(ledger.snapshot(account="live:public")) == 13


def test_a_one_row_snapshot_is_not_empty():
    """Must-survive control for the empty rule: one reported position is a snapshot."""
    ledger, broker, _ = _public_world()
    result = _public(ledger, returns=broker[:1]).reconcile()
    assert len(ledger.snapshot(account="live:public")) == 1
    assert {e["action"] for e in result.absent} == {"closed"}


# ── unarmed and dry-run ─────────────────────────────────────────────────────


def test_unarmed_the_row_is_stamped_absent_but_keeps_its_quantity():
    ledger, broker, _ = _public_world()
    result = _public(ledger, returns=broker, policy=AbsentPolicy()).reconcile()
    ghost = ledger.row("live:public", "SKHYV")
    assert ghost.local_qty == 20 and ghost.broker_qty == 20
    assert ghost.extras[ABSENT_REASON]["reason"] == ABSENT_REASON
    assert "closed_at" not in ghost.extras[ABSENT_REASON]
    assert [e["action"] for e in result.absent] == ["marked"]
    assert AbsentPolicy() == AbsentPolicy(write=True, close=False)  # the default is unarmed


def test_dry_run_writes_nothing_about_absent_rows_and_reports_the_close():
    ledger, broker, _ = _public_world()
    result = _public(
        ledger, returns=broker, policy=AbsentPolicy(write=False, close=True)
    ).reconcile()
    ghost = ledger.row("live:public", "SKHYV")
    assert ghost.local_qty == 20 and ABSENT_REASON not in ghost.extras
    assert not [w for w in ledger.writes if "SKHYV" in w]
    (entry,) = result.absent
    assert entry["action"] == "would_close"
    assert (entry["account"], entry["id"], entry["qty"], entry["mark_cents"]) == (
        "live:public",
        1_280_648,
        20,
        17_214,
    )
    assert entry["value_cents"] == 344_280


def test_a_row_the_broker_reports_again_is_reopened_and_its_stamp_cleared():
    ledger, broker, _ = _public_world()
    _public(ledger, returns=broker).reconcile()
    assert ledger.row("live:public", "SKHYV").local_qty == 0
    back = BrokerPosition(
        contract_id="SKHYV", side=Side.BUY, quantity=20, avg_entry_cents=16800,
        domain="equities", asset_class="us_equity", current_price_cents=17000,
    )  # fmt: skip
    result = _public(ledger, returns=[*broker, back]).reconcile()
    row = ledger.row("live:public", "SKHYV")
    assert row.local_qty == 20 and row.extras[ABSENT_REASON] is None
    assert result.absent == []


def test_a_row_the_broker_reports_is_never_absent():
    """Must-survive control for the predicate: (contract_id, side) both match."""
    ledger, broker, _ = _public_world()
    result = _public(ledger, returns=broker).reconcile()
    assert [e["contract_id"] for e in result.absent] == ["SKHYV"]
    assert ledger.row("live:public", "SKHY").local_qty == 20


def test_the_same_symbol_on_the_other_side_is_absent():
    """A BUY row whose broker position is now SELL is a different position."""
    ledger, broker, _ = _public_world()
    flipped = [
        BrokerPosition(
            contract_id=p.contract_id, side=Side.SELL if p.contract_id == "MU" else p.side,
            quantity=p.quantity, avg_entry_cents=p.avg_entry_cents, domain="equities",
            asset_class="us_equity", current_price_cents=p.current_price_cents,
        )
        for p in broker
    ]  # fmt: skip
    result = _public(ledger, returns=flipped).reconcile()
    assert sorted(e["contract_id"] for e in result.absent) == ["MU", "SKHYV"]
    assert ledger.row("live:public", "MU", "BUY").local_qty == 0
    assert ledger.row("live:public", "MU", "SELL").local_qty == 3


# ── Alpaca, through the real client parse of a recorded /v2/positions body ──


def _alpaca(body: Any, policy=ARMED):
    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.exchanges.alpaca.client import AlpacaClient
    from sibyl.positions.reconcilers.alpaca import AlpacaReconciler

    fx = _load("alpaca_paper_2026-10-09.json")
    ledger = FakeLedger()
    for row in fx["ledger"]:
        ledger.seed(fx["account"], "alpaca", row)
    client = AlpacaClient(auth=AlpacaAuth(api_key="k", api_secret="s", paper=True))
    client._request = AsyncMock(return_value=fx["v2_positions"] if body == "recorded" else body)  # type: ignore[method-assign]
    balances = MagicMock()
    balances.reassign_account.return_value = (0, 0)
    rec = AlpacaReconciler(client=client, ledger=ledger, balances=balances)  # type: ignore[arg-type]
    rec.absent_policy = policy
    return rec, ledger, fx


def test_a_recorded_alpaca_body_closes_the_expired_option_ghosts():
    rec, ledger, fx = _alpaca("recorded")
    assert rec.account == "broker-paper:equities-alpaca"
    result = rec.reconcile()
    assert result.ok and result.rows_seen == 4
    closed = {e["contract_id"]: e for e in result.absent}
    assert set(closed) == {"AAPL260724P00270000", "SPY260918P00749000"}
    assert all(e["action"] == "closed" and e["expired"] is True for e in closed.values())
    assert closed["AAPL260724P00270000"]["value_cents"] == 17_900
    for cid in closed:
        assert ledger.row(rec.account, cid, "SELL").local_qty == 0
    open_rows = ledger.snapshot(account=rec.account)
    assert sorted((r.contract_id, r.side) for r in open_rows) == [
        ("ADBE", "BUY"),
        ("DRI", "BUY"),
        ("SPY261023P00745000", "BUY"),
        ("SPY261023P00750000", "SELL"),
    ]
    # Value over the open rows is the broker's own (unsigned, pre-M2) sum.
    body_sum = sum(
        round(float(p["current_price"]) * 100) * abs(int(p["qty"]))
        * (100 if p["asset_class"] == "us_option" else 1)
        for p in fx["v2_positions"]
    )  # fmt: skip
    assert sum(r.mark_cents * r.local_qty for r in open_rows) == body_sum  # type: ignore[operator]


def test_a_non_list_alpaca_body_is_an_empty_snapshot_and_closes_nothing():
    """``get_positions`` turns a 204 / empty body / an object into ``[]``: the
    error path the empty rule exists for."""
    rec, ledger, _ = _alpaca({})
    result = rec.reconcile()
    assert result.rows_seen == 0
    assert len(ledger.snapshot(account=rec.account)) == 6
    assert {e["action"] for e in result.absent} == {"refused_empty"}


def test_an_option_that_has_not_expired_is_not_marked_expired():
    rec, ledger, fx = _alpaca(_load("alpaca_paper_2026-10-09.json")["v2_positions"][:3])
    result = rec.reconcile()
    by = {e["contract_id"]: e for e in result.absent}
    # expiry 2026-10-23, judged against the snapshot's own US Eastern day
    today_et = civil_day(datetime.now(UTC), Basis.KALSHI_ET)
    assert by["SPY261023P00750000"]["expired"] is (today_et > date(2026, 10, 23))
    assert by["AAPL260724P00270000"]["expired"] is True


def test_an_alpaca_row_the_broker_reports_again_is_reopened_and_its_stamp_cleared():
    rec, ledger, fx = _alpaca(_load("alpaca_paper_2026-10-09.json")["v2_positions"][:3])
    rec.absent_policy = AbsentPolicy()  # unarmed: SPY261023P00750000 is stamped
    rec.reconcile()
    row = ledger.row(rec.account, "SPY261023P00750000", "SELL")
    assert row.extras[ABSENT_REASON]["reason"] == ABSENT_REASON
    rec2, _, _ = _alpaca("recorded")
    rec2._ledger = ledger
    rec2.reconcile()
    assert ledger.row(rec.account, "SPY261023P00750000", "SELL").extras[ABSENT_REASON] is None


# ── paper: 'reconciled' is the state file's own last write ──────────────────


def test_paper_rows_are_stamped_with_the_state_files_last_write(tmp_path):
    """positions-04: a frozen crypto state file read 'reconciled 51s ago'."""
    state = tmp_path / "paper_crypto_state.json"
    state.write_text(
        json.dumps(
            {"positions": {"KXETH-26AUG2909-B2437": {
                "side": "no", "quantity": 1, "fills_fifo": [[34, 1]], "mark_cents": 66}}}
        )
    )  # fmt: skip
    written = datetime(2026, 8, 29, 13, 34, 54, tzinfo=UTC)
    os.utime(state, (written.timestamp(), written.timestamp()))
    led = MagicMock()
    led.apply_broker_truth.return_value = True
    led.snapshot.return_value = []
    PaperStateReconciler(data_dir=tmp_path, ledger=led).reconcile()
    assert led.apply_broker_truth.call_args.kwargs["ts"] == written
    assert led.apply_mark.call_args.kwargs["ts"] == written


# ── the CLI: --dry-run, the arm, --confirm-empty (driven through main) ──────


def _script():
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[4] / "scripts" / "positions_reconcile.py"
    spec = importlib.util.spec_from_file_location("positions_reconcile_absent", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("dry_run", "env", "write", "close"),
    [
        (False, {}, True, False),  # deployed and unarmed: stamp only
        (False, {"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}, True, True),  # armed
        (False, {"SIBYL_RECONCILE_CLOSE_ABSENT": "true"}, True, False),  # only "1" arms
        (True, {"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}, False, True),  # a dry run writes nothing
    ],
)
def test_only_the_env_var_arms_the_close_and_a_dry_run_writes_nothing(dry_run, env, write, close):
    policy = _script().absent_policy(dry_run=dry_run, confirm_empty=["live:public"], environ=env)
    assert (policy.write, policy.close) == (write, close)
    assert policy.confirm_empty == frozenset({"live:public"})


def _drive(monkeypatch, capsys, argv, *, env=None, returns=None):
    mod = _script()
    ledger, broker, _ = _public_world()
    rec = _public(ledger, returns=broker if returns is None else returns, policy=AbsentPolicy())
    monkeypatch.setattr(mod, "_build_reconcilers", lambda only: [rec])
    monkeypatch.setattr(mod, "_check_drift_after", lambda: {"n_breaches": 0})
    monkeypatch.setattr(mod, "_record_nav_snapshot", lambda: False)
    monkeypatch.setattr(mod, "_write_outcome_lesson", lambda summary, drift: None)
    monkeypatch.setattr(mod, "_escalate", lambda summary, drift: False)
    monkeypatch.setattr("sys.argv", ["positions_reconcile.py", *argv])
    monkeypatch.delenv("SIBYL_RECONCILE_CLOSE_ABSENT", raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    rc = mod.main()
    return rc, ledger, capsys.readouterr().out


def test_the_first_prod_run_dry_run_lists_what_would_close_and_writes_nothing(monkeypatch, capsys):
    rc, ledger, out = _drive(
        monkeypatch, capsys, ["--dry-run"], env={"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}
    )
    assert rc == 0
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert ABSENT_REASON not in ledger.row("live:public", "SKHYV").extras
    assert (
        "[absent] live:public: 1 absent at broker, value_cents=344280 {'would_close': 1} "
        "(dry run: nothing written)"
    ) in out
    assert (
        "[absent]   would_close id=1280648 SKHYV/BUY qty=20 mark_cents=17214 "
        "value_cents=344280 last_seen=2026-07-11T06:18:33.632905+00:00"
    ) in out
    payload = json.loads(out.strip().splitlines()[-1])
    assert payload["reconcilers"][0]["absent"][0]["action"] == "would_close"


def test_an_armed_run_closes_and_reports_it(monkeypatch, capsys):
    rc, ledger, out = _drive(monkeypatch, capsys, [], env={"SIBYL_RECONCILE_CLOSE_ABSENT": "1"})
    assert rc == 0
    assert ledger.row("live:public", "SKHYV").local_qty == 0
    assert (
        "[absent] live:public: 1 absent at broker, value_cents=344280 {'closed': 1} (close armed)"
        in out
    )


def test_an_unarmed_run_stamps_only(monkeypatch, capsys):
    rc, ledger, out = _drive(monkeypatch, capsys, [])
    assert rc == 0
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert ledger.row("live:public", "SKHYV").extras[ABSENT_REASON]["reason"] == ABSENT_REASON
    assert (
        "{'marked': 1} (close not armed, stamped only; SIBYL_RECONCILE_CLOSE_ABSENT=1 arms it)"
        in out
    )


def test_confirm_empty_reaches_the_reconciler(monkeypatch, capsys):
    rc, ledger, out = _drive(
        monkeypatch, capsys, ["--confirm-empty", "live:public"],
        env={"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}, returns=[],
    )  # fmt: skip
    assert rc == 0
    assert ledger.snapshot(account="live:public") == []
    assert "{'closed': 13} (close armed)" in out


def test_a_closed_row_is_not_listed_again():
    """The pass reads OPEN rows: the next armed run has nothing left to close."""
    ledger, broker, _ = _public_world()
    _public(ledger, returns=broker).reconcile()
    again = _public(ledger, returns=broker).reconcile()
    assert again.absent == [] and again.rows_orphaned == 0
