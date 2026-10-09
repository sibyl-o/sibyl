"""``positions_vs_broker``: the ledger's open rows against one broker fetch (#2508, M1).

The fixtures are the recorded ones the reconciler tests use: the 13 open live:public
rows gmk's PG held at 2026-10-09T17:00Z, and Public's 12-position answer (SKHYV gone).
Every fetch is injected; no broker is called (the Alpaca client's HTTP call is faked).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from sibyl.doctor import all_probes, get_probe, run_probes
from sibyl.doctor.probe import Severity
from sibyl.doctor.probes import positions_vs_broker as pvb
from sibyl.markets.base import DroppedPosition, PositionsSnapshot, Side
from sibyl.markets.base import Position as BrokerPosition

REPO = Path(__file__).resolve().parents[3]
FIXTURE = REPO / "tests/unit/positions/test_reconcilers/fixtures/public_live_2026-10-09.json"
LIVE = "live:public"


class Ledger:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    def snapshot(self, *, account: str, open_only: bool = True) -> list[Any]:
        """The real predicate: open is ``local_qty > 0 OR broker_qty > 0``."""
        self.calls.append({"account": account, "open_only": open_only})
        return [
            r
            for r in self.rows
            if r.account == account
            and (not open_only or r.local_qty > 0 or (getattr(r, "broker_qty", 0) or 0) > 0)
        ]


def _snap(positions: list[Any], dropped: list[Any] = ()) -> PositionsSnapshot:  # type: ignore[assignment]
    return PositionsSnapshot(
        positions=tuple(positions), dropped=tuple(dropped), raw_count=len(positions) + len(dropped)
    )


def _world(*, ghost: bool = True) -> tuple[Ledger, list[BrokerPosition]]:
    fx = json.loads(FIXTURE.read_text())
    rows, broker = [], []
    for r in fx["ledger"]:
        if r["contract_id"] in fx["broker_omits"]:
            if ghost:
                rows.append(SimpleNamespace(account=LIVE, contract_id=r["contract_id"], side="BUY",
                                            local_qty=r["local_qty"], mark_cents=r["mark_cents"]))  # fmt: skip
            continue
        rows.append(SimpleNamespace(account=LIVE, contract_id=r["contract_id"], side="BUY",
                                    local_qty=r["local_qty"], mark_cents=r["mark_cents"]))  # fmt: skip
        broker.append(
            BrokerPosition(
                contract_id=r["contract_id"], side=Side.BUY, quantity=r["local_qty"],
                avg_entry_cents=r["avg_entry_cents"], domain="equities", asset_class="us_equity",
                current_price_cents=r["mark_cents"],
            )
        )  # fmt: skip
    return Ledger(rows), broker


def _run(ledger: Ledger, sources: list[tuple[str, Any]]):
    """Each source's fetch returns a list here; the probe reads a snapshot of it."""
    wrapped = [(a, (lambda f=f: _snap(f()))) for a, f in sources]
    (result,) = run_probes([pvb.PositionsVsBrokerProbe(ledger=ledger, sources=wrapped)])
    return result


# ── red-first: the SKHYV ghost fails the probe, with its id ─────────────────


def test_the_skhyv_ghost_is_critical_on_real_capital_with_its_id():
    ledger, broker = _world()
    result = _run(ledger, [(LIVE, lambda: broker)])
    (f,) = result.findings
    assert f.severity is Severity.CRITICAL
    assert f.measured["only_in_ledger"] == ["SKHYV/BUY"]
    assert (f.measured["ledger_open_rows"], f.measured["broker_positions"]) == (13, 12)
    assert (f.measured["ledger_value_cents"], f.measured["broker_value_cents"]) == (
        2_671_386,
        2_327_106,
    )
    assert f.measured["value_gap_cents"] == 344_280
    assert "SKHYV/BUY" in f.headline


def test_after_the_close_the_account_is_ok():
    ledger, broker = _world(ghost=False)
    (f,) = _run(ledger, [(LIVE, lambda: broker)]).findings
    assert f.severity is Severity.OK
    assert f.measured["value_gap_cents"] == 0


def test_one_fetch_per_account():
    ledger, broker = _world(ghost=False)
    calls = []

    def fetch():
        calls.append(1)
        return broker

    _run(ledger, [(LIVE, fetch), ("broker-paper:equities-alpaca", lambda: [])])
    assert len(calls) == 1
    assert [c["account"] for c in ledger.calls] == [LIVE, "broker-paper:equities-alpaca"]
    assert all(c["open_only"] for c in ledger.calls)


def test_a_broker_paper_mismatch_is_warn():
    ledger, broker = _world()
    for r in ledger.rows:
        r.account = "broker-paper:equities-alpaca"
    (f,) = _run(ledger, [("broker-paper:equities-alpaca", lambda: broker)]).findings
    assert f.severity is Severity.WARN


def test_a_broker_position_missing_from_the_ledger_fails():
    ledger, broker = _world(ghost=False)
    ledger.rows = [r for r in ledger.rows if r.contract_id != "MU"]
    (f,) = _run(ledger, [(LIVE, lambda: broker)]).findings
    assert f.severity is Severity.CRITICAL
    assert f.measured["only_at_broker"] == ["MU/BUY"]


def test_a_quantity_mismatch_fails_with_both_quantities():
    ledger, broker = _world(ghost=False)
    next(r for r in ledger.rows if r.contract_id == "TSM").local_qty = 4
    (f,) = _run(ledger, [(LIVE, lambda: broker)]).findings
    assert f.severity is Severity.CRITICAL
    assert f.measured["qty_mismatch"] == ["TSM/BUY: ledger 4 broker 3"]


def test_a_side_mismatch_is_two_ids():
    ledger, broker = _world(ghost=False)
    next(r for r in ledger.rows if r.contract_id == "MU").side = "SELL"
    (f,) = _run(ledger, [(LIVE, lambda: broker)]).findings
    assert (f.measured["only_in_ledger"], f.measured["only_at_broker"]) == (["MU/SELL"], ["MU/BUY"])


# ── the value comparison and its tolerance ──────────────────────────────────


def test_a_x100_mark_with_matching_ids_fails_on_value():
    ledger, broker = _world(ghost=False)
    next(r for r in ledger.rows if r.contract_id == "SYK").mark_cents *= 100
    (f,) = _run(ledger, [(LIVE, lambda: broker)]).findings
    assert f.severity is Severity.CRITICAL
    assert f.measured["only_in_ledger"] == f.measured["qty_mismatch"] == []
    assert f.measured["value_gap_cents"] == 27_912 * 99 * 3


def _shifted(gap_cents: int) -> Any:
    """A world whose ledger value differs from the broker's by exactly ``gap_cents``."""
    ledger, broker = _world(ghost=False)
    next(r for r in ledger.rows if r.contract_id == "TTDKY").mark_cents += gap_cents // 50  # qty 50
    return _run(ledger, [(LIVE, lambda: broker)]).findings[0]


def test_tolerance_is_two_percent_of_the_broker_value():
    tol = 2_327_106 * 200 // 10_000
    assert tol == 46_542
    assert _shifted(46_500).severity is Severity.OK  # under the tolerance
    assert _shifted(46_550).severity is Severity.CRITICAL  # just past it
    assert _shifted(46_550).measured["value_tolerance_cents"] == tol


@pytest.mark.parametrize(
    ("mark", "severity"),
    [
        (10_200, Severity.OK),
        (10_201, Severity.CRITICAL),
        (9_800, Severity.OK),
        (9_799, Severity.CRITICAL),
    ],
)
def test_the_tolerance_bound_is_inclusive_and_judged_by_size(mark, severity):
    """Broker value 10,000c: tolerance 200c. A gap of exactly 200c either way passes."""
    rows = [
        SimpleNamespace(account=LIVE, contract_id="A", side="BUY", local_qty=1, mark_cents=mark)
    ]
    broker = [BrokerPosition(contract_id="A", side=Side.BUY, quantity=1, avg_entry_cents=1,
                             current_price_cents=10_000)]  # fmt: skip
    f = pvb.compare(LIVE, rows, broker)
    assert f.measured["value_tolerance_cents"] == 200
    assert f.severity is severity


def test_the_floor_applies_to_a_small_account():
    rows = [
        SimpleNamespace(account=LIVE, contract_id="A", side="BUY", local_qty=1, mark_cents=1_099)
    ]
    broker = [BrokerPosition(contract_id="A", side=Side.BUY, quantity=1, avg_entry_cents=1,
                             current_price_cents=1_000)]  # fmt: skip
    f = pvb.compare(LIVE, rows, broker)
    assert f.measured["value_tolerance_cents"] == 100 and f.severity is Severity.OK
    rows[0].mark_cents = 1_101
    assert pvb.compare(LIVE, rows, broker).severity is Severity.CRITICAL


def test_an_option_is_valued_with_its_multiplier():
    rows = [SimpleNamespace(account="broker-paper:x", contract_id="SPY261023P00745000", side="BUY",
                            local_qty=1, mark_cents=5_800)]  # fmt: skip
    broker = [BrokerPosition(contract_id="SPY261023P00745000", side=Side.BUY, quantity=1,
                             avg_entry_cents=320, multiplier=100, current_price_cents=58)]  # fmt: skip
    f = pvb.compare("broker-paper:x", rows, broker)
    assert f.measured["broker_value_cents"] == 5_800 and f.severity is Severity.OK


# ── the instrument ──────────────────────────────────────────────────────────


def test_a_broker_that_cannot_be_read_is_an_error_not_a_pass():
    ledger, _ = _world()

    def fetch():
        raise ConnectionError("public get_portfolio timed out")

    result = _run(ledger, [(LIVE, fetch)])
    assert result.severity is Severity.ERROR
    (f,) = result.findings
    assert f.severity is Severity.ERROR and f.headline.startswith("live:public: not checked")


def test_an_account_without_credentials_is_named(monkeypatch):
    for var in ("PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID", "ALPACA_API_KEY", "ALPACA_API_SECRET"):
        monkeypatch.delenv(var, raising=False)
    ledger, _ = _world()
    result = run_probes([pvb.PositionsVsBrokerProbe(ledger=ledger)])[0]
    assert [f.headline for f in result.findings] == [
        "public: not checked here, its credentials are absent",
        "alpaca: not checked here, its credentials are absent",
    ]
    assert {f.severity for f in result.findings} == {Severity.NOTE}
    assert ledger.calls == []


def test_the_probe_is_registered_and_the_digest_expects_it():
    assert get_probe("positions_vs_broker").name == "positions_vs_broker"
    assert "positions_vs_broker" in {p.name for p in all_probes()}
    import importlib.util

    spec = importlib.util.spec_from_file_location("_digest_pvb", REPO / "scripts/doctor_digest.py")
    assert spec is not None and spec.loader is not None
    digest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(digest)
    assert "positions_vs_broker" in digest.EXPECTED_PROBES


@pytest.mark.parametrize("module", ["sibyl.doctor", "sibyl.doctor.probes.positions_vs_broker"])
def test_importing_it_loads_no_ledger_broker_or_db_code(module):
    """The doctor is on every ``sibyl`` CLI start, the weather books' included."""
    code = (
        f"import sys; import {module}; "
        "print([m for m in sys.modules if m.startswith(('sibyl.positions', 'sibyl.exchanges', "
        "'sibyl.db', 'psycopg2', 'httpx', 'public_api_sdk'))])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True,
        env={"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin"},
    ).stdout.strip()  # fmt: skip
    assert out == "[]"


def test_a_position_the_broker_lists_twice_fails_on_count():
    """Same ids on both sides and the value within tolerance (the second listing has
    no price), but the broker reports 13 positions to the ledger's 12."""
    ledger, broker = _world(ghost=False)
    twice = BrokerPosition(contract_id="DIOD", side=Side.BUY, quantity=11, avg_entry_cents=8500)
    (f,) = _run(ledger, [(LIVE, lambda: [*broker, twice])]).findings
    assert f.measured["only_in_ledger"] == f.measured["only_at_broker"] == []
    assert f.measured["qty_mismatch"] == [] and f.measured["value_gap_cents"] == 0
    assert (f.measured["ledger_open_rows"], f.measured["broker_positions"]) == (12, 13)
    assert f.severity is Severity.CRITICAL


# ── round-1 fold: accounts are isolated, blindness is never OK ──────────────


def test_one_accounts_failed_read_does_not_hide_anothers_finding():
    """A failed Alpaca read is that account's ERROR; Public's SKHYV ghost is still
    reported CRITICAL, in either order."""
    ledger, broker = _world()

    def down():
        raise ConnectionError("alpaca /v2/positions timed out")

    for order in ([("broker-paper:equities-alpaca", down), (LIVE, lambda: broker)],
                  [(LIVE, lambda: broker), ("broker-paper:equities-alpaca", down)]):  # fmt: skip
        result = _run(ledger, order)
        by = {f.headline.split(":", 2)[0] + ":" + f.headline.split(":", 2)[1]: f
              for f in result.findings}  # fmt: skip
        assert by["live:public"].severity is Severity.CRITICAL
        assert by["live:public"].measured["only_in_ledger"] == ["SKHYV/BUY"]
        assert by["broker-paper:equities-alpaca"].severity is Severity.ERROR
        assert result.severity is Severity.ERROR


@pytest.mark.parametrize(
    ("account", "severity"), [(LIVE, Severity.ERROR), ("broker-paper:x", Severity.WARN)]
)
def test_a_row_unpriced_on_both_sides_is_not_ok(account, severity):
    """Both sums add 0 for it, so a value match would be vacuous."""
    rows = [SimpleNamespace(account=account, contract_id="A", side="BUY", local_qty=100,
                            mark_cents=None)]  # fmt: skip
    broker = [BrokerPosition(contract_id="A", side=Side.BUY, quantity=100, avg_entry_cents=1)]
    f = pvb.compare(account, rows, broker)
    assert f.severity is severity
    assert f.measured["unpriced"] == ["A/BUY"]
    assert "not verified" in f.headline


def test_a_row_priced_on_either_side_is_not_unpriced():
    """Must-survive control: one price is enough to be seen by the value check."""
    rows = [SimpleNamespace(account=LIVE, contract_id="A", side="BUY", local_qty=1,
                            mark_cents=10_000)]  # fmt: skip
    broker = [BrokerPosition(contract_id="A", side=Side.BUY, quantity=1, avg_entry_cents=1,
                             current_price_cents=10_000)]  # fmt: skip
    f = pvb.compare(LIVE, rows, broker)
    assert f.measured["unpriced"] == [] and f.severity is Severity.OK


def test_a_dropped_holding_with_a_ledger_row_is_named_not_called_absent():
    """MUST 1 keeps DIOD's row open when Public holds 0.9 share: the probe says so."""
    ledger, broker = _world(ghost=False)
    kept = [p for p in broker if p.contract_id != "DIOD"]
    dropped = [DroppedPosition(contract_id="DIOD", side=Side.BUY, raw_quantity="0.9")]
    rows = ledger.snapshot(account=LIVE)
    f = pvb.compare(LIVE, rows, kept, dropped=dropped, raw_count=12)
    assert f.severity is Severity.CRITICAL
    assert f.measured["dropped_by_parse"] == ["DIOD/BUY: broker 0.9, ledger 11"]
    assert f.measured["only_in_ledger"] == []
    assert (f.measured["broker_raw_positions"], f.measured["broker_positions"]) == (12, 11)


def test_a_holding_the_real_alpaca_parse_drops_is_visible(monkeypatch):
    """Through the probe's own default path and the REAL AlpacaClient parse: Alpaca
    lists 5 positions, one of them 0.3 share of XOM (rounds to 0). The ledger holds
    the other 4 and agrees with the parse on all of them; before the fold the probe
    said OK, blind to the fifth holding."""
    from sibyl.exchanges.alpaca.client import AlpacaClient

    fx = json.loads((FIXTURE.parent / "alpaca_paper_2026-10-09.json").read_text())
    body = [*fx["v2_positions"], {**fx["v2_positions"][0], "symbol": "XOM", "qty": "0.3"}]
    monkeypatch.setattr(AlpacaClient, "_request", AsyncMock(return_value=body))
    for var in ("PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID", "ALPACA_PAPER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    account = "broker-paper:equities-alpaca"
    rows = [
        SimpleNamespace(account=account, contract_id=r["contract_id"], side=r["side"],
                        local_qty=r["local_qty"], mark_cents=r["mark_cents"])
        for r in fx["ledger"]
        if r["contract_id"] in {p["symbol"] for p in fx["v2_positions"]}
    ]  # fmt: skip
    (result,) = run_probes([pvb.PositionsVsBrokerProbe(ledger=Ledger(rows))])
    by = {f.headline.split(":")[0]: f for f in result.findings}
    f = next(f for f in result.findings if f.headline.startswith(account))
    assert by["public"].severity is Severity.NOTE
    assert f.severity is Severity.WARN
    assert f.measured["dropped_by_parse"] == ["XOM/BUY: broker 0.3, not in the ledger"]
    assert (f.measured["broker_raw_positions"], f.measured["broker_positions"]) == (5, 4)
    assert f.measured["only_in_ledger"] == f.measured["qty_mismatch"] == []


def test_a_closed_row_is_not_compared():
    """The ledger read is open rows only: a row the reconciler closed is history."""
    ledger, broker = _world(ghost=False)
    ledger.rows.append(SimpleNamespace(account=LIVE, contract_id="SKHYV", side="BUY",
                                       local_qty=0, broker_qty=0, mark_cents=17_214))  # fmt: skip
    (f,) = _run(ledger, [(LIVE, lambda: broker)]).findings
    assert f.severity is Severity.OK


def test_a_source_that_returns_a_bare_list_is_that_accounts_error():
    """A bare list cannot say what the parse dropped, so it is not a reading."""
    ledger, broker = _world(ghost=False)
    probe = pvb.PositionsVsBrokerProbe(ledger=ledger, sources=[(LIVE, lambda: broker)])
    (result,) = run_probes([probe])
    (f,) = result.findings
    assert f.severity is Severity.ERROR and "PositionsSnapshot" in f.headline


# ── round-2 fold (ADJUDICATION_R2 SHOULDs) ──────────────────────────────────


def test_a_sub_share_holding_with_no_ledger_row_is_a_warn_not_a_daily_critical():
    """R-d: XOM 0.15 share at Public with no ledger row (the reconciler never writes a
    dropped holding), and the ledger agrees with the parse on everything else. That is
    by design, so it is WARN on real capital, named, not a CRITICAL every day."""
    ledger, broker = _world(ghost=False)
    xom = [DroppedPosition(contract_id="XOM", side=Side.BUY, raw_quantity="0.15")]
    f = pvb.compare(LIVE, ledger.snapshot(account=LIVE), broker, dropped=xom)
    assert f.severity is Severity.WARN
    assert "sub-share holding, not tracked (by design)" in f.headline and "XOM/BUY" in f.headline
    assert f.measured["dropped_by_parse"] == ["XOM/BUY: broker 0.15, not in the ledger"]
    # Must-survive control: with a real mismatch beside it, the account is CRITICAL.
    ghost, broker = _world()
    f = pvb.compare(LIVE, ghost.snapshot(account=LIVE), broker, dropped=xom)
    assert f.severity is Severity.CRITICAL


def test_a_reconciler_that_cannot_be_built_is_that_accounts_error(monkeypatch):
    """A survivor of the round-2 sweep (the constructor ``try``): Public's reconciler
    raises when built. That is live:public's ERROR, named by its account; Alpaca is
    still checked. No broker is called."""
    import sibyl.positions.reconcilers.alpaca as alpaca_mod
    import sibyl.positions.reconcilers.public as public_mod

    for var in ("PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID", "ALPACA_API_KEY", "ALPACA_API_SECRET"):
        monkeypatch.setenv(var, "x")

    class Broken:
        def __init__(self, **kw: Any) -> None:
            raise RuntimeError("PublicAuth: no such account")

    class Alpaca:
        account = "broker-paper:equities-alpaca"

        def __init__(self, **kw: Any) -> None:
            pass

        def fetch_snapshot(self) -> PositionsSnapshot:
            return _snap([])

    monkeypatch.setattr(public_mod, "PublicReconciler", Broken)
    monkeypatch.setattr(alpaca_mod, "AlpacaReconciler", Alpaca)
    ledger, _ = _world(ghost=False)
    (result,) = run_probes([pvb.PositionsVsBrokerProbe(ledger=ledger)])
    assert result.error is None
    public = next(f for f in result.findings if "PublicAuth" in f.headline)
    assert public.severity is Severity.ERROR
    assert public.headline.startswith("live:public: not checked")
    alpaca = next(f for f in result.findings if f.headline.startswith(Alpaca.account))
    assert alpaca.severity is Severity.OK


def test_unpriced_rows_are_named_in_a_mismatch_headline():
    """Kimi LOW 6: on a mismatch, the unpriced rows were in ``measured`` only."""
    ledger, broker = _world()  # the SKHYV ghost: CRITICAL
    rows = [*ledger.snapshot(account=LIVE),
            SimpleNamespace(account=LIVE, contract_id="ZZZ", side="BUY", local_qty=1,
                            mark_cents=None)]  # fmt: skip
    broker = [
        *broker,
        BrokerPosition(contract_id="ZZZ", side=Side.BUY, quantity=1, avg_entry_cents=1),
    ]
    f = pvb.compare(LIVE, rows, broker)
    assert f.severity is Severity.CRITICAL
    assert "SKHYV/BUY" in f.headline and "ZZZ/BUY: unpriced" in f.headline
