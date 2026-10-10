"""``positions_vs_broker``: the ledger's open rows against one broker fetch (#2508, M1).

The fixtures are the recorded ones the reconciler tests use: the 13 open live:public
rows gmk's PG held at 2026-10-09T17:00Z, and Public's 12-position answer (SKHYV gone).
Every fetch is injected; no broker is called (the Alpaca client's HTTP call is faked).
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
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
    said OK, blind to the fifth holding.

    #2509 round 2 (OpenAI LOW, test fidelity): the bodies model the source. The XOM
    entry carries its own price and market value (0.3 x $112.40 = $33.72), and the
    account read's equity holds it, as Alpaca's does ("Cash + long_market_value +
    short_market_value"). The identity counts it as an explained, untracked term (GLM
    MEDIUM, Kimi LOW): at 5f6dde984 its 3,372c missed the 2,431c bound. Round 3: the
    identity is the ledger plus that term against Alpaca's own market values, and the
    account read is its own finding (the reads agree here)."""
    from sibyl.exchanges.alpaca.client import AlpacaClient

    fx = json.loads((FIXTURE.parent / "alpaca_paper_2026-10-09.json").read_text())
    xom = {**fx["v2_positions"][0], "symbol": "XOM", "qty": "0.3", "avg_entry_price": "110",
           "current_price": "112.4", "market_value": "33.72", "cost_basis": "33",
           "unrealized_pl": "0.72"}  # fmt: skip
    body = [*fx["v2_positions"], xom]
    acct = json.loads((FIXTURE.parent / "alpaca_paper_account_2026-10-09.json").read_text())
    with_xom = {**acct["v2_account"], "equity": "98339.31", "portfolio_value": "98339.31"}
    bodies = {"/v2/positions": body, "/v2/account": with_xom}  # #2509: both reads
    monkeypatch.setattr(
        AlpacaClient, "_request", AsyncMock(side_effect=lambda method, path, **kw: bodies[path])
    )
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
    probe = pvb.PositionsVsBrokerProbe(ledger=Ledger(rows), balances=Balances({account: 9_724_595}))
    (result,) = run_probes([probe])
    by = {f.headline.split(":")[0]: f for f in result.findings}
    f, identity, reads, cash = (f for f in result.findings if f.headline.startswith(account))
    assert by["public"].severity is Severity.NOTE
    assert f.severity is Severity.WARN
    assert identity.severity is reads.severity is Severity.OK
    assert identity.measured["untracked"] == ["XOM/BUY 0.3: 3372c"]
    assert identity.measured["untracked_value_cents"] == 98_339_31 - 98_305_59 == 3_372
    assert identity.measured["identity_gap_cents"] == reads.measured["reads_gap_cents"] == 0
    assert reads.measured["positions_read_value_cents"] == 105_964 + 3_372
    assert cash.measured["cash_gap_cents"] == 0 and cash.severity is Severity.OK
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
    still checked, its positions and (#2509) its equity. No broker is called."""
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

        def fetch_account(self) -> Any:  # #2509: the probe's equity read
            return SimpleNamespace(cash_cents=500, equity_cents=500)

    monkeypatch.setattr(public_mod, "PublicReconciler", Broken)
    monkeypatch.setattr(alpaca_mod, "AlpacaReconciler", Alpaca)
    ledger, _ = _world(ghost=False)
    probe = pvb.PositionsVsBrokerProbe(ledger=ledger, balances=Balances({Alpaca.account: 500}))
    (result,) = run_probes([probe])
    assert result.error is None
    public = next(f for f in result.findings if "PublicAuth" in f.headline)
    assert public.severity is Severity.ERROR
    assert public.headline.startswith("live:public: not checked")
    alpaca = [f for f in result.findings if f.headline.startswith(Alpaca.account)]
    assert [f.severity for f in alpaca] == [Severity.OK] * 4
    assert "market value" in alpaca[1].headline and "two reads agree" in alpaca[2].headline
    assert "cash row" in alpaca[3].headline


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


# ── #2509 (plan M2): short legs are signed on both sides ────────────────────

ALPACA_FX = REPO / "tests/unit/positions/test_reconcilers/fixtures/alpaca_paper_2026-10-09.json"
ACCOUNT_FX = (
    REPO / "tests/unit/positions/test_reconcilers/fixtures/alpaca_paper_account_2026-10-09.json"
)
BPAPER = "broker-paper:equities-alpaca"


def _alpaca_world() -> tuple[list[Any], list[BrokerPosition], dict[str, Any], Any]:
    """The four broker-paper rows Alpaca still reports, the real client's parse of the
    recorded /v2/positions body, the body itself, and the parsed /v2/account body."""
    import asyncio
    from unittest.mock import AsyncMock

    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.exchanges.alpaca.client import AlpacaClient
    from sibyl.exchanges.alpaca.schemas import AlpacaAccount

    fx = json.loads(ALPACA_FX.read_text())
    live = {p["symbol"] for p in fx["v2_positions"]}
    rows = [
        SimpleNamespace(account=BPAPER, contract_id=r["contract_id"], side=r["side"],
                        local_qty=r["local_qty"], mark_cents=r["mark_cents"])
        for r in fx["ledger"] if r["contract_id"] in live
    ]  # fmt: skip
    client = AlpacaClient(auth=AlpacaAuth(api_key="k", api_secret="s", paper=True))
    client._request = AsyncMock(return_value=fx["v2_positions"])  # type: ignore[method-assign]
    broker = asyncio.run(client.get_positions())
    account = AlpacaAccount.from_api(json.loads(ACCOUNT_FX.read_text())["v2_account"])
    return rows, broker, fx, account


def _alpaca_snap(body: list[dict[str, Any]] | None = None) -> PositionsSnapshot:
    """The REAL client's snapshot of ``body`` (default: the recorded /v2/positions body):
    its holdings carry Alpaca's own market value, in Alpaca's own sign (#2509 round 3)."""
    import asyncio

    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.exchanges.alpaca.client import AlpacaClient

    client = AlpacaClient(auth=AlpacaAuth(api_key="k", api_secret="s", paper=True))
    reply = json.loads(ALPACA_FX.read_text())["v2_positions"] if body is None else body
    client._request = AsyncMock(return_value=reply)  # type: ignore[method-assign]
    return asyncio.run(client.get_positions_snapshot())


def _held(*legs: tuple[BrokerPosition, str, int | None]) -> PositionsSnapshot:
    """A snapshot of kept positions, each with the broker's own quantity and market value
    (``BrokerHolding``), for an input the real parse can no longer produce."""
    from sibyl.markets.base import BrokerHolding

    return PositionsSnapshot(
        positions=tuple(p for p, _, _ in legs), dropped=(), raw_count=len(legs),
        holdings=tuple(
            BrokerHolding(contract_id=p.contract_id, side=p.side, raw_quantity=raw,
                          kept_quantity=int(p.quantity), market_value_cents=mv)
            for p, raw, mv in legs
        ),
    )  # fmt: skip


def test_a_short_leg_is_signed_on_both_sides():
    rows = [SimpleNamespace(account=BPAPER, contract_id="SPY261023P00750000", side="SELL",
                            local_qty=1, mark_cents=7_800)]  # fmt: skip
    broker = [BrokerPosition(contract_id="SPY261023P00750000", side=Side.SELL, quantity=1,
                             avg_entry_cents=381, multiplier=100, current_price_cents=78)]  # fmt: skip
    f = pvb.compare(BPAPER, rows, broker)
    assert (f.measured["ledger_value_cents"], f.measured["broker_value_cents"]) == (-7_800, -7_800)
    assert f.severity is Severity.OK


def test_both_sums_are_alpacas_own_signed_market_value():
    rows, broker, fx, _ = _alpaca_world()
    alpaca = sum(round(float(p["market_value"]) * 100) for p in fx["v2_positions"])
    assert alpaca == 59_574 + 48_390 + 5_800 - 7_800 == 105_964
    f = pvb.compare(BPAPER, rows, broker)
    assert f.measured["ledger_value_cents"] == f.measured["broker_value_cents"] == alpaca
    assert f.severity is Severity.OK


@pytest.mark.parametrize(
    ("ledger_mark", "severity"), [(10_300, Severity.OK), (10_401, Severity.WARN)]
)
def test_the_value_tolerance_is_judged_on_gross_value_not_the_net(ledger_mark, severity):
    """A long and a short of 10,000c each net to 0, but both marks can be stale: the
    tolerance stays 2% of the 20,000c gross, as it was before values were signed."""
    rows = [
        SimpleNamespace(account=BPAPER, contract_id="L", side="BUY", local_qty=1, mark_cents=ledger_mark),
        SimpleNamespace(account=BPAPER, contract_id="S", side="SELL", local_qty=1, mark_cents=10_000),
    ]  # fmt: skip
    broker = [
        BrokerPosition(contract_id="L", side=Side.BUY, quantity=1, avg_entry_cents=1, current_price_cents=10_000),
        BrokerPosition(contract_id="S", side=Side.SELL, quantity=1, avg_entry_cents=1, current_price_cents=10_000),
    ]  # fmt: skip
    f = pvb.compare(BPAPER, rows, broker)
    assert f.measured["broker_value_cents"] == 0
    assert f.measured["value_tolerance_cents"] == 400
    assert f.severity is severity


# ── #2509 (plan M3) + rounds 1-3: the ledger's value against Alpaca's own market value ──
#
# Round 3 (ADJUDICATION_R3 MUST 1): the identity is the ledger's signed value plus what the
# ledger by design cannot hold (``untracked``) against the sum of the positions read's own
# ``market_value``, in ALPACA'S OWN SIGN. Cash and equity are no part of it, so a move
# between the positions read and the account read cannot reach it. The account read's
# equity less its cash is compared with that same sum apart (``compare_reads``, WARN at
# most), and the STORED cash row with the read's cash (``compare_cash_row``, WARN at most).


def _account(cash: int, equity: int) -> Any:
    return SimpleNamespace(cash_cents=cash, equity_cents=equity)


def test_the_ledger_value_is_alpacas_own_market_value():
    rows, _, _, _ = _alpaca_world()
    f = pvb.compare_equity(BPAPER, rows, _alpaca_snap())
    assert f.measured["identity_gap_cents"] == 0
    assert f.measured["ledger_value_cents"] == f.measured["positions_read_value_cents"] == 105_964
    assert f.measured["identity_tolerance_cents"] == 121_564 * 200 // 10_000 == 2_431
    assert f.measured["side_disagrees"] == [] and f.measured["untracked"] == []
    assert f.severity is Severity.OK


def test_a_short_stored_as_long_misses_the_market_value_by_twice_its_value():
    rows, _, _, _ = _alpaca_world()
    next(r for r in rows if r.side == "SELL").side = "BUY"
    f = pvb.compare_equity(BPAPER, rows, _alpaca_snap())
    assert f.measured["identity_gap_cents"] == 2 * 7_800
    assert f.severity is Severity.WARN


@pytest.mark.parametrize(("extra", "severity"), [(2_431, Severity.OK), (2_432, Severity.WARN),
                                                 (-2_431, Severity.OK), (-2_432, Severity.WARN)])  # fmt: skip
def test_the_identity_tolerance_bound_is_inclusive(extra, severity):
    """Re-pinned (ADJUDICATION_R3 MUST 5) to the identity it names: a ledger mark off by
    ``extra`` opens it by that much, against 2% of the broker's gross (2,431c). Its old
    rows moved the account read's cash, which no longer enters the identity."""
    rows, _, _, _ = _alpaca_world()
    next(r for r in rows if r.contract_id == "SPY261023P00745000").mark_cents += extra
    f = pvb.compare_equity(BPAPER, rows, _alpaca_snap())
    assert f.measured["identity_gap_cents"] == extra
    assert f.measured["identity_tolerance_cents"] == 2_431
    assert f.severity is severity


def test_the_identity_tolerance_is_the_brokers_gross_not_the_ledgers():
    """Round-1 SHOULD (GLM): a ghost row, only in the ledger, inflated the ledger's gross;
    the bound is 2% of the broker's gross from this run's positions fetch, as compare()'s."""
    rows, _, _, _ = _alpaca_world()
    ghost = SimpleNamespace(account=BPAPER, contract_id="GHOST", side="BUY", local_qty=1,
                            mark_cents=2_450)  # fmt: skip
    f = pvb.compare_equity(BPAPER, [*rows, ghost], _alpaca_snap())
    assert f.measured["identity_gap_cents"] == 2_450
    assert f.measured["identity_tolerance_cents"] == 2_431  # the ledger's would be 2,480
    assert f.severity is Severity.WARN


def test_an_identity_mismatch_on_real_capital_is_critical():
    rows, _, _, _ = _alpaca_world()
    next(r for r in rows if r.side == "SELL").side = "BUY"
    f = pvb.compare_equity("live:equities-alpaca", rows, _alpaca_snap())
    assert f.severity is Severity.CRITICAL


def test_the_identity_finding_names_its_benign_causes():
    """Round-1 SHOULD: the remedy names what can open the gap without a ledger error.
    Round 3: a sub-share holding or a rounded quantity no longer opens it (it is counted,
    ``untracked``), so the remedy says so instead of naming it as a cause (H2); and the
    inferred text says exactly which move cannot open it."""
    rows, _, _, _ = _alpaca_world()
    next(r for r in rows if r.side == "SELL").side = "BUY"
    f = pvb.compare_equity(BPAPER, rows, _alpaca_snap())
    assert f.severity is Severity.WARN
    for cause in ("marks up to one reconcile old", "a fill since", "ghost row", "only_in_ledger",
                  "dropped_by_parse", "already counted (untracked)"):  # fmt: skip
        assert cause in f.remedy, cause
    assert "a move between the positions read and the account read cannot open it" in f.inferred
    assert "a fill since the last reconcile can" in f.inferred


# ── #2509 round 3 (MUST 1, 4): the broker's own sign, and the side parse ─────


LIVE_ALPACA = "live:equities-alpaca"


def _leg(cid: str, side: Side, qty: int, price: int) -> BrokerPosition:
    return BrokerPosition(contract_id=cid, side=side, quantity=qty, avg_entry_cents=1,
                          domain="equities", asset_class="us_equity", current_price_cents=price)  # fmt: skip


def _row(cid: str, side: str, qty: int, mark: int | None, account: str = LIVE_ALPACA) -> Any:
    return SimpleNamespace(account=account, contract_id=cid, side=side, local_qty=qty,
                           mark_cents=mark)  # fmt: skip


def test_taus_side_parse_repro_is_critical_on_real_capital():
    """tau's repro (review_db02r2/tau_repro_side_parse.py): one short leg worth 100,000c
    read as long, so the ledger row is BUY and the parse's side is BUY. At 5f6dde984:
    CRITICAL (gap 200,000c); at b1863a660 the precondition shared the parse's sign and
    gave WARN "not judged". Alpaca's own sign (-100,000c) is independent of our parse, so
    the identity sees the leg twice over, and names the holding whose side disagrees."""
    snap = _held((_leg("XYZ", Side.BUY, 1, 100_000), "-1", -100_000))
    f = pvb.compare_equity(LIVE_ALPACA, [_row("XYZ", "BUY", 1, 100_000)], snap)
    assert f.severity is Severity.CRITICAL
    assert f.measured["identity_gap_cents"] == 200_000
    assert f.measured["positions_read_value_cents"] == -100_000
    assert f.measured["side_disagrees"] == ["XYZ/BUY"]
    assert "XYZ/BUY" in f.headline and "side disagrees with the broker's own sign" in f.headline
    # Must-survive control, tau's: the same leg parsed and stored as SELL.
    snap = _held((_leg("XYZ", Side.SELL, 1, 100_000), "-1", -100_000))
    f = pvb.compare_equity(LIVE_ALPACA, [_row("XYZ", "SELL", 1, 100_000)], snap)
    assert f.severity is Severity.OK and f.measured["side_disagrees"] == []


@pytest.mark.parametrize(
    ("side", "mv", "named"),
    [(Side.BUY, -50, True), (Side.SELL, 50, True), (Side.BUY, 0, False), (Side.SELL, 0, False),
     (Side.BUY, 50, False), (Side.SELL, -50, False)],
)  # fmt: skip
def test_a_side_that_disagrees_with_the_brokers_sign_is_named_even_inside_the_bound(
    side, mv, named
):
    """A 50c leg beside a 100,000c one: twice it (100c) is inside the bound (2,001c), so
    only the side check can see it. A nonzero sign against the side is WARN on any
    account, never OK and never CRITICAL by itself; a zero value has no sign."""
    big = _leg("BIG", Side.BUY, 1, 100_000)
    small = _leg("SMALL", side, 1, 50)
    snap = _held((big, "1", 100_000), (small, "1" if side is Side.BUY else "-1", mv))
    s = "BUY" if side is Side.BUY else "SELL"
    rows = [_row("BIG", "BUY", 1, 100_000), _row("SMALL", s, 1, abs(mv) or 50)]
    f = pvb.compare_equity(LIVE_ALPACA, rows, snap)
    assert f.measured["side_disagrees"] == ([f"SMALL/{s}"] if named else [])
    assert abs(f.measured["identity_gap_cents"]) <= f.measured["identity_tolerance_cents"]
    assert f.severity is (Severity.WARN if named else Severity.OK)
    assert (f"SMALL/{s}" in f.headline) is named


def test_a_snapshot_without_the_brokers_market_values_is_blind_not_estimated():
    """MUST 3: no parsed-basis fallback. A positions read whose client reports no market
    values (Public's) values none of its holdings: blind, named, never our parse."""
    rows, broker, _, _ = _alpaca_world()
    for account, severity in ((LIVE_ALPACA, Severity.ERROR), (BPAPER, Severity.WARN)):
        f = pvb.compare_equity(account, rows, _snap(broker))
        assert f.severity is severity
        assert f.measured["unvalued"] == sorted(f"{p.contract_id}/{pvb._side(p)}" for p in broker)
        assert f.measured["identity_compared"] == 0
        assert "4 holding(s) carry no market value" in f.headline
    # An empty read is valued, at 0: it is not blind.
    assert pvb.compare_equity(LIVE_ALPACA, [], _snap([])).severity is Severity.OK


@pytest.mark.parametrize("value", [None, "absent", "abc", "NaN", "1e307", True])
@pytest.mark.parametrize(
    ("account", "severity"), [(LIVE_ALPACA, Severity.ERROR), (BPAPER, Severity.WARN)]
)
def test_one_holding_without_a_market_value_blinds_the_identity(account, severity, value):
    """MUST 3, through the real parse: the unpriced-row convention, naming the holding.
    Never WARN "not judged", and never OK."""
    body = json.loads(ALPACA_FX.read_text())["v2_positions"]
    body[1] = {k: v for k, v in body[1].items() if k != "market_value"}
    if value != "absent":
        body[1]["market_value"] = value
    rows, _, _, _ = _alpaca_world()
    f = pvb.compare_equity(account, rows, _alpaca_snap(body))
    assert f.severity is severity
    assert f.measured["unvalued"] == ["ADBE/BUY"] and "ADBE/BUY" in f.headline
    assert "not judged" not in f.headline


def test_a_dropped_holding_without_a_market_value_blinds_the_identity_too():
    """A survivor of the round-3 sweep (B6): the same rule for a holding the parse drops.
    0.3 XOM with no market_value is part of R like any other holding; R is unknown."""
    body = json.loads(ALPACA_FX.read_text())["v2_positions"]
    xom = {"symbol": "XOM", "asset_class": "us_equity", "qty": "0.3", "side": "long",
           "avg_entry_price": "110", "current_price": "112.4", "market_value": None,
           "cost_basis": "33", "unrealized_pl": "0.72"}  # fmt: skip
    rows, _, _, account = _alpaca_world()
    snap = _alpaca_snap([*body, xom])
    f = pvb.compare_equity(LIVE_ALPACA, rows, snap)
    assert f.severity is Severity.ERROR
    assert f.measured["unvalued"] == ["XOM/BUY"] and "XOM/BUY" in f.headline
    assert pvb.compare_reads(LIVE_ALPACA, snap, account) is None


def test_an_untracked_short_counts_in_its_own_sign():
    """A dropped SHORT sub-share holding (0.4 sh, Alpaca's -5,000c) with no ledger row is
    explained at its own negative value; abs() of it would open a 10,000c gap."""
    short = {"symbol": "ZZZ", "asset_class": "us_equity", "qty": "-0.4", "side": "short",
             "avg_entry_price": "125", "current_price": "125", "market_value": "-50",
             "cost_basis": "-50", "unrealized_pl": "0"}  # fmt: skip
    f = pvb.compare_equity(LIVE_ALPACA, [], _alpaca_snap([short]))
    assert f.measured["untracked"] == ["ZZZ/SELL -0.4: -5000c"]
    assert (f.measured["untracked_value_cents"], f.measured["positions_read_value_cents"]) == (
        -5_000, -5_000
    )  # fmt: skip
    assert f.measured["identity_gap_cents"] == 0 and f.severity is Severity.OK
    assert f.measured["side_disagrees"] == []


@pytest.mark.parametrize(
    ("qty", "kept", "mv", "remainder"),
    [("10.4", 10, "1040", 4_000), ("-10.4", 10, "-1040", -4_000), ("10.6", 11, "1060", -4_000),
     ("2.5", 2, "250", 5_000), ("10", 10, "1000", None)],
)  # fmt: skip
def test_a_kept_holdings_rounded_remainder_is_an_explained_term(qty, kept, mv, remainder):
    """The reviewer's H2 (SHOULD): 10.4 sh is parsed and stored as 10, so the ledger lacks
    0.4 of Alpaca's value, and on live: the identity was CRITICAL every day while
    compare() was OK. The remainder, market_value x (raw - kept) / raw, is counted,
    measured and named; a whole quantity has none."""
    side = "short" if qty.startswith("-") else "long"
    body = [{"symbol": "XYZ", "asset_class": "us_equity", "qty": qty, "side": side,
             "avg_entry_price": "100", "current_price": "100", "market_value": mv,
             "cost_basis": mv, "unrealized_pl": "0"}]  # fmt: skip
    snap = _alpaca_snap(body)
    assert [int(p.quantity) for p in snap.positions] == [kept]
    row = _row("XYZ", "SELL" if side == "short" else "BUY", kept, 10_000)
    f = pvb.compare_equity(LIVE_ALPACA, [row], snap)
    assert f.severity is Severity.OK and f.measured["identity_gap_cents"] == 0
    assert f.measured["untracked_value_cents"] == (remainder or 0)
    if remainder is None:
        assert f.measured["untracked"] == [] and "untracked" not in f.headline
    else:
        label = f"XYZ/{row.side} {qty}, {kept} kept: {remainder}c"
        assert f.measured["untracked"] == [label] and f"XYZ/{row.side} {qty}" in f.headline


@pytest.mark.parametrize(
    ("raw", "mv", "mark", "remainder"),
    [("1.4", 100, 71, 29), ("1.2", 15, 13, 2), ("1.2", 25, 21, 4)],
)  # fmt: skip
def test_a_remainder_is_rounded_to_the_cent_half_to_even(raw, mv, mark, remainder):
    """100c x 0.4/1.4 is 28.57c: 29c, not truncated to 28c. 15c x 0.2/1.2 is 2.5c: half to
    even, 2c, as Python's round() in the client's parse; 25c x 0.2/1.2 is 4.17c: 4c."""
    snap = _held((_leg("XYZ", Side.BUY, 1, mark), raw, mv))
    f = pvb.compare_equity(LIVE_ALPACA, [_row("XYZ", "BUY", 1, mark)], snap)
    assert f.measured["untracked_value_cents"] == remainder
    assert f.measured["identity_gap_cents"] == mark + remainder - mv


def test_an_identity_that_cannot_be_computed_is_that_accounts_error(monkeypatch):
    """Per-account isolation (#2508) holds for the identity too: a holding whose quantity
    cannot be read as a number is that account's ERROR, and the account read, the cash
    row and the next account are still judged."""
    bad = _held((_leg("XYZ", Side.BUY, 1, 100), "one", 100))
    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger([_row("XYZ", "BUY", 1, 100)]),
        sources=[(LIVE_ALPACA, lambda: bad), (BPAPER, lambda: _snap([]))],
        balances=Balances({LIVE_ALPACA: 0, BPAPER: 0}),
        equity_sources=[(LIVE_ALPACA, lambda: _account(0, 100)), (BPAPER, lambda: _account(0, 0))],
    )  # fmt: skip
    (result,) = run_probes([probe])
    assert result.error is None
    live = [f for f in result.findings if f.headline.startswith(LIVE_ALPACA)]
    paper = [f for f in result.findings if f.headline.startswith(BPAPER)]
    assert [f.severity for f in live] == [Severity.OK, Severity.ERROR, Severity.OK, Severity.OK]
    assert live[1].headline.startswith(f"{LIVE_ALPACA}: identity not checked, the read failed")
    assert live[1].measured["identity_compared"] == 0
    assert [f.severity for f in paper] == [Severity.OK] * 4


# ── the stored cash row against the same read: WARN at most ─────────────────

NOW = datetime(2026, 10, 9, 18, 0, tzinfo=UTC)


def _cash_row(cents: int, age: timedelta | None) -> Any:
    return SimpleNamespace(account=BPAPER, broker="alpaca", cash_cents=cents,
                           reconciled_ts=None if age is None else NOW - age)  # fmt: skip


def test_a_cash_row_holding_equity_is_a_warn():
    """live-02: the row held 9,830,559c, Alpaca's equity, rewritten every 10 minutes, so a
    row written 5 minutes ago is judged on its amount: the 105,964c gap (the positions,
    counted twice) passes 0.5% of the broker's equity (49,152c)."""
    _, _, _, account = _alpaca_world()
    f = pvb.compare_cash_row(BPAPER, [_cash_row(9_830_559, timedelta(minutes=5))], account,
                             now=NOW)  # fmt: skip
    assert f.measured["cash_gap_cents"] == 105_964
    assert f.measured["cash_tolerance_cents"] == 9_830_559 * 50 // 10_000 == 49_152
    assert f.measured["cash_row_age_s"] == 300
    assert f.severity is Severity.WARN
    assert "9830559" in f.headline


def test_a_cash_row_that_matches_is_ok():
    _, _, _, account = _alpaca_world()
    f = pvb.compare_cash_row(BPAPER, [_cash_row(9_724_595, timedelta(hours=6))], account,
                             now=NOW)  # fmt: skip
    assert f.measured["cash_gap_cents"] == 0
    assert f.severity is Severity.OK


@pytest.mark.parametrize(("extra", "severity"), [(49_152, Severity.OK), (49_153, Severity.WARN),
                                                 (-49_152, Severity.OK), (-49_153, Severity.WARN)])  # fmt: skip
def test_a_fresh_cash_rows_bound_is_inclusive(extra, severity):
    _, _, _, account = _alpaca_world()
    row = _cash_row(9_724_595 + extra, timedelta(minutes=5))
    f = pvb.compare_cash_row(BPAPER, [row], account, now=NOW)
    assert f.measured["cash_gap_cents"] == extra
    assert f.severity is severity


@pytest.mark.parametrize(
    ("age_s", "extra", "severity"),
    [
        (1_200, 49_152, Severity.OK),  # written within two reconciles: a cash move
        (1_201, 101, Severity.WARN),  # older: the cash pass stopped writing, the floor
        (1_201, 100, Severity.OK),  # the floor is inclusive
        (1_201, -101, Severity.WARN),
    ],
)
def test_a_cash_row_older_than_two_reconciles_is_held_to_the_floor(age_s, extra, severity):
    _, _, _, account = _alpaca_world()
    row = _cash_row(9_724_595 + extra, timedelta(seconds=age_s))
    f = pvb.compare_cash_row(BPAPER, [row], account, now=NOW)
    assert f.measured["cash_row_age_s"] == age_s
    assert f.severity is severity


@pytest.mark.parametrize(("extra", "severity"), [(100, Severity.OK), (101, Severity.WARN)])
def test_a_fresh_cash_row_on_a_small_account_keeps_the_floor(extra, severity):
    """0.5% of a 10,000c equity is 50c; a fresh row still gets the 100c floor."""
    row = _cash_row(4_000 + extra, timedelta(minutes=5))
    f = pvb.compare_cash_row(BPAPER, [row], _account(4_000, 10_000), now=NOW)
    assert f.measured["cash_tolerance_cents"] == 100
    assert f.severity is severity


def test_a_cash_row_with_no_timestamp_is_held_to_the_floor():
    """An unknown age is not a fresh row."""
    _, _, _, account = _alpaca_world()
    f = pvb.compare_cash_row(BPAPER, [_cash_row(9_724_595 + 101, None)], account, now=NOW)
    assert f.measured["cash_row_age_s"] is None
    assert f.measured["cash_tolerance_cents"] == 100
    assert f.severity is Severity.WARN


def test_one_undated_cash_row_makes_the_age_unknown():
    """A dated row beside an undated one: the account's row age is unknown, the floor."""
    _, _, _, account = _alpaca_world()
    rows = [_cash_row(9_724_495, timedelta(minutes=5)), _cash_row(201, None)]
    f = pvb.compare_cash_row(BPAPER, rows, account, now=NOW)
    assert f.measured["cash_row_age_s"] is None
    assert f.severity is Severity.WARN  # 101c past the floor


def test_two_cash_rows_are_summed_and_aged_by_the_older():
    """nav sums an account's cash rows; the stalest one decides the row's age."""
    _, _, _, account = _alpaca_world()
    rows = [_cash_row(9_724_495, timedelta(minutes=5)), _cash_row(201, timedelta(hours=2))]
    f = pvb.compare_cash_row(BPAPER, rows, account, now=NOW)
    assert f.measured["ledger_cash_cents"] == 9_724_696
    assert f.measured["cash_row_age_s"] == 7_200
    assert f.severity is Severity.WARN  # 101c past the floor


def test_a_cash_mismatch_is_never_critical_on_real_capital():
    """Round 1: never CRITICAL from cash staleness alone."""
    _, _, _, account = _alpaca_world()
    row = _cash_row(0, timedelta(days=3))
    f = pvb.compare_cash_row("live:equities-alpaca", [row], account, now=NOW)
    assert f.severity is Severity.WARN


def test_an_account_with_no_cash_row_is_named_absent_not_zero():
    _, _, _, account = _alpaca_world()
    f = pvb.compare_cash_row(BPAPER, [], account, now=NOW)
    assert f.measured["ledger_cash_cents"] is None
    assert f.measured["cash_gap_cents"] == -9_724_595
    assert "cash row absent" in f.headline and f.severity is Severity.WARN


def test_an_absent_cash_row_is_a_warn_even_beside_zero_cash():
    """No row means the cash pass never wrote one: never 'the cash row matches'."""
    f = pvb.compare_cash_row(BPAPER, [], _account(0, 0), now=NOW)
    assert f.measured["cash_gap_cents"] == 0
    assert f.severity is Severity.WARN and "cash row absent" in f.headline


def test_the_cash_finding_names_a_cash_move_as_benign():
    _, _, _, account = _alpaca_world()
    f = pvb.compare_cash_row(BPAPER, [_cash_row(0, timedelta(minutes=5))], account, now=NOW)
    assert f.severity is Severity.WARN
    for cause in ("a cash move", "since the row was written", "cash_unreadable"):
        assert cause in f.remedy, cause


# ── the probe: one account read, one ledger read, one cash-row read per account ──


class Balances:
    def __init__(self, cash: dict[str, int], *, age: timedelta = timedelta(minutes=1)) -> None:
        self.cash = cash
        self.age = age
        self.calls: list[str] = []

    def snapshot(self, *, account: str) -> list[Any]:
        self.calls.append(account)
        ts = datetime.now(UTC) - self.age
        return [SimpleNamespace(account=account, broker="alpaca", cash_cents=self.cash[account],
                                reconciled_ts=ts)] if account in self.cash else []  # fmt: skip


def test_the_probe_checks_equity_from_one_account_read_and_one_ledger_read():
    rows, broker, _, account = _alpaca_world()
    ledger = Ledger(rows)
    balances = Balances({BPAPER: account.cash_cents})
    reads: list[str] = []

    def fetch_account():
        reads.append("account")
        return account

    probe = pvb.PositionsVsBrokerProbe(
        ledger=ledger, sources=[(BPAPER, _alpaca_snap)],
        balances=balances, equity_sources=[(BPAPER, fetch_account)],
    )  # fmt: skip
    (result,) = run_probes([probe])
    positions, identity, agree, cash = result.findings
    assert {f.severity for f in (positions, identity, agree, cash)} == {Severity.OK}
    assert identity.measured["identity_gap_cents"] == agree.measured["reads_gap_cents"] == 0
    assert cash.measured["cash_gap_cents"] == 0
    assert reads == ["account"]
    assert [c["account"] for c in ledger.calls] == [BPAPER]
    assert balances.calls == [BPAPER]


def test_a_cash_move_since_the_last_cash_write_is_not_a_position_error():
    """DeepSeek R2 (repro_q1.py): no positions, the cash row written at 100,000c, then a
    $3 dividend, so Alpaca's fresh read says cash = equity = 100,300c. At d29a46eda the
    equity check added the STORED cash, so this was CRITICAL on live:. The identity takes
    no cash at all (round 3), and the 300c on a row written 5 minutes ago fits the cash
    row's 0.5%-of-equity bound (501c)."""
    live = "live:equities-alpaca"
    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger([]), sources=[(live, lambda: _snap([]))],
        balances=Balances({live: 100_000}, age=timedelta(minutes=5)),
        equity_sources=[(live, lambda: _account(100_300, 100_300))],
    )  # fmt: skip
    findings = run_probes([probe])[0].findings
    assert [f.severity for f in findings] == [Severity.OK] * 4
    assert findings[3].measured["cash_gap_cents"] == -300


def test_a_stale_cash_row_after_a_cash_move_is_a_warn_never_critical():
    """The same move on a row the cash pass stopped writing an hour ago: WARN, and the
    position identity stays OK."""
    live = "live:equities-alpaca"
    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger([]), sources=[(live, lambda: _snap([]))],
        balances=Balances({live: 100_000}, age=timedelta(hours=1)),
        equity_sources=[(live, lambda: _account(100_300, 100_300))],
    )  # fmt: skip
    findings = run_probes([probe])[0].findings
    assert [f.severity for f in findings] == [Severity.OK] * 3 + [Severity.WARN]


def test_a_ghost_row_does_not_widen_the_identity_bound():
    """Round-1 SHOULD through the probe: a 2,450c ghost fits 2% of the ledger's gross
    (2,480c) but not the broker's (2,431c), so the identity fails (and the positions
    check names the ghost)."""
    rows, _, _, account = _alpaca_world()
    ghost = SimpleNamespace(account=BPAPER, contract_id="GHOST", side="BUY", local_qty=1,
                            mark_cents=2_450)  # fmt: skip
    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger([*rows, ghost]), sources=[(BPAPER, _alpaca_snap)],
        balances=Balances({BPAPER: account.cash_cents}), equity_sources=[(BPAPER, lambda: account)],
    )  # fmt: skip
    positions, identity, agree, cash = run_probes([probe])[0].findings
    assert positions.measured["only_in_ledger"] == ["GHOST/BUY"]
    assert identity.measured["identity_tolerance_cents"] == 2_431
    assert identity.severity is Severity.WARN
    assert agree.severity is cash.severity is Severity.OK


def test_the_probe_reads_alpaca_equity_from_a_fresh_reconciler(monkeypatch):
    """``fetch_snapshot`` runs its own event loop; a second ``asyncio.run`` on the same
    AlpacaClient would meet a closed one, so the account read gets its own instance."""
    for var in ("ALPACA_API_KEY", "ALPACA_API_SECRET"):
        monkeypatch.setenv(var, "x")
    for var in ("PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID"):
        monkeypatch.delenv(var, raising=False)
    rows, broker, _, account = _alpaca_world()
    built: list[Any] = []

    class FakeAlpaca:
        def __init__(self, *, ledger: Any) -> None:
            self.account = BPAPER
            self.reads: list[str] = []
            built.append(self)

        def fetch_snapshot(self) -> PositionsSnapshot:
            self.reads.append("positions")
            return _alpaca_snap()

        def fetch_account(self) -> Any:
            self.reads.append("account")
            return account

    monkeypatch.setattr("sibyl.positions.reconcilers.alpaca.AlpacaReconciler", FakeAlpaca)
    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger(rows), balances=Balances({BPAPER: account.cash_cents})
    )
    (result,) = run_probes([probe])
    assert [f.severity for f in result.findings] == [Severity.NOTE] + [Severity.OK] * 4
    assert [b.reads for b in built] == [["positions"], ["account"]]


def test_an_equity_reader_that_cannot_be_built_keeps_the_positions_check(monkeypatch):
    """Round-1 SHOULD (GLM, Kimi): the account reader is built in its own ``try``, so its
    failure is that account's ERROR and the positions check still runs. Round 3: the
    identity needs no account read, so it is judged too; the failure names what does."""
    for var in ("ALPACA_API_KEY", "ALPACA_API_SECRET"):
        monkeypatch.setenv(var, "x")
    for var in ("PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID"):
        monkeypatch.delenv(var, raising=False)
    rows, _, _, account = _alpaca_world()
    built: list[Any] = []

    class SecondFails:
        def __init__(self, *, ledger: Any) -> None:
            if built:
                raise RuntimeError("AlpacaAuth: second client refused")
            built.append(self)
            self.account = BPAPER

        def fetch_snapshot(self) -> PositionsSnapshot:
            return _alpaca_snap()

        def fetch_account(self) -> Any:
            return account

    monkeypatch.setattr("sibyl.positions.reconcilers.alpaca.AlpacaReconciler", SecondFails)
    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger(rows), balances=Balances({BPAPER: account.cash_cents})
    )
    (result,) = run_probes([probe])
    assert result.error is None
    note, positions, identity, failed = result.findings
    assert note.severity is Severity.NOTE
    assert failed.severity is Severity.ERROR
    assert failed.headline.startswith(
        f"{BPAPER}: account value and cash row not checked, the read failed"
    )
    assert failed.measured["account_value_compared"] == failed.measured["cash_row_compared"] == 0
    assert "second client refused" in failed.headline
    assert positions.severity is identity.severity is Severity.OK
    assert positions.headline.startswith(BPAPER) and "market value" not in positions.headline
    assert identity.measured["identity_gap_cents"] == 0


def test_an_account_whose_positions_read_failed_is_not_equity_checked_but_its_cash_row_is():
    """No positions read means no market values: neither the identity nor the account
    value is checked, an ERROR, never a guess; the cash row needs only the account read."""
    _, _, _, account = _alpaca_world()

    def down():
        raise ConnectionError("alpaca /v2/positions timed out")

    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger([]), sources=[(BPAPER, down)],
        balances=Balances({BPAPER: account.cash_cents}), equity_sources=[(BPAPER, lambda: account)],
    )  # fmt: skip
    positions, unread, cash = run_probes([probe])[0].findings
    assert positions.severity is unread.severity is Severity.ERROR
    assert unread.headline == (
        f"{BPAPER}: identity and account value not checked, its positions read failed"
    )
    assert unread.measured["identity_compared"] == unread.measured["account_value_compared"] == 0
    assert cash.severity is Severity.OK


def test_a_failed_account_read_is_that_accounts_error_and_hides_nothing_else():
    """#2508's isolation holds for the account read too: the failed read is ERROR for
    that account, its positions finding and its identity (which needs no account read,
    round 3) stay, and a later account is still judged. ADJUDICATION_R3 MUST 5 restores
    the CRITICAL for the account still checked: live: holds the recorded positions, and
    its ledger holds none of them."""
    rows, _, _, account = _alpaca_world()
    live = "live:equities-alpaca"

    def down():
        raise ConnectionError("alpaca /v2/account timed out")

    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger(rows), sources=[(BPAPER, _alpaca_snap), (live, _alpaca_snap)],
        balances=Balances({BPAPER: account.cash_cents}),
        equity_sources=[(BPAPER, down), (live, lambda: account)],
    )  # fmt: skip
    (result,) = run_probes([probe])
    positions, live_positions, identity, failed, live_identity, live_agree, live_cash = (
        result.findings
    )
    assert positions.severity is identity.severity is Severity.OK
    assert live_positions.severity is Severity.CRITICAL
    assert failed.severity is Severity.ERROR
    # Round 2 (Kimi LOW): a failed account read names what it leaves unchecked.
    assert failed.headline.startswith(
        f"{BPAPER}: account value and cash row not checked, the read failed"
    )
    assert failed.measured["account_value_compared"] == failed.measured["cash_row_compared"] == 0
    assert live_identity.headline.startswith(live)
    assert live_identity.severity is Severity.CRITICAL
    assert live_identity.measured["identity_gap_cents"] == -105_964
    assert live_agree.severity is Severity.OK  # the broker's own two reads agree
    assert live_cash.severity is Severity.WARN and "cash row absent" in live_cash.headline


def test_a_failed_cash_row_read_is_that_accounts_error_and_keeps_the_equity_finding():
    rows, _, _, account = _alpaca_world()

    class Down:
        def snapshot(self, *, account: str) -> list[Any]:
            raise OSError("balances table unreadable")

    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger(rows), sources=[(BPAPER, _alpaca_snap)], balances=Down(),
        equity_sources=[(BPAPER, lambda: account)],
    )  # fmt: skip
    positions, identity, agree, cash = run_probes([probe])[0].findings
    assert {f.severity for f in (positions, identity, agree)} == {Severity.OK}
    assert cash.severity is Severity.ERROR
    assert cash.headline.startswith(f"{BPAPER}: cash row not checked, the read failed")
    assert cash.measured["cash_row_compared"] == 0


# ── per id: opposite errors cannot net out (#2508 round-1 SHOULD, on #2509's signs) ──


def _long_and_short(long_mark: int, short_mark: int) -> tuple[list[Any], list[BrokerPosition]]:
    """A long and a short leg, each 10,000c at the broker: net 0, gross 20,000c (tol 400c)."""
    rows = [
        SimpleNamespace(account=BPAPER, contract_id="L", side="BUY", local_qty=1, mark_cents=long_mark),
        SimpleNamespace(account=BPAPER, contract_id="S", side="SELL", local_qty=1, mark_cents=short_mark),
    ]  # fmt: skip
    broker = [
        BrokerPosition(contract_id="L", side=Side.BUY, quantity=1, avg_entry_cents=1, current_price_cents=10_000),
        BrokerPosition(contract_id="S", side=Side.SELL, quantity=1, avg_entry_cents=1, current_price_cents=10_000),
    ]  # fmt: skip
    return rows, broker


def test_two_marks_stale_the_same_way_on_a_long_and_a_short_do_not_net_out():
    """Both ledger marks high (600c, 700c): signed, the long is +600 and the short -700,
    so the net gap is -100c, inside the 400c tolerance. Per id the gaps sum to 1,300c,
    and the ids are named largest first."""
    rows, broker = _long_and_short(10_600, 10_700)
    f = pvb.compare(BPAPER, rows, broker)
    assert f.measured["value_gap_cents"] == -100
    assert f.measured["value_gap_by_id_cents"] == 1_300
    assert f.measured["value_mismatch"] == [
        "S/SELL: ledger -10700c broker -10000c",
        "L/BUY: ledger 10600c broker 10000c",
    ]
    assert f.severity is Severity.WARN
    assert "S/SELL: ledger -10700c broker -10000c, L/BUY: ledger 10600c" in f.headline


@pytest.mark.parametrize(
    ("long_mark", "severity"), [(10_200, Severity.OK), (10_201, Severity.WARN)]
)
def test_the_per_id_bound_is_inclusive_on_the_sum_of_the_id_gaps(long_mark, severity):
    """The short's mark is 200c high (gap -200), the long's 200c or 201c high: the net
    gap is 0 or 1c, so only the per-id sum (400c or 401c, tolerance 400c) can decide."""
    rows, broker = _long_and_short(long_mark, 10_200)
    f = pvb.compare(BPAPER, rows, broker)
    assert f.measured["value_gap_cents"] == long_mark - 10_200
    assert f.measured["value_gap_by_id_cents"] == long_mark - 10_000 + 200
    assert f.measured["value_tolerance_cents"] == 400
    assert f.severity is severity


def test_a_per_id_mismatch_on_real_capital_is_critical():
    rows, broker = _long_and_short(10_600, 10_600)
    for r in rows:
        r.account = LIVE
    assert pvb.compare(LIVE, rows, broker).severity is Severity.CRITICAL


def test_a_sub_share_holding_does_not_soften_a_per_id_mismatch():
    """DB-01 round 2's untracked sub-share WARN is for an account where everything else
    matches: a per-id value mismatch beside it (net gap -100c, inside the 400c
    tolerance) stays CRITICAL on real capital and names the ids."""
    xom = [DroppedPosition(contract_id="XOM", side=Side.BUY, raw_quantity="0.15")]
    rows, broker = _long_and_short(10_600, 10_700)
    for r in rows:
        r.account = LIVE
    f = pvb.compare(LIVE, rows, broker, dropped=xom)
    assert f.measured["value_gap_cents"] == -100
    assert f.severity is Severity.CRITICAL
    assert "S/SELL: ledger -10700c broker -10000c" in f.headline
    # Must-survive control: the same holding with the ids inside the tolerance is the WARN.
    rows, broker = _long_and_short(10_100, 10_000)
    for r in rows:
        r.account = LIVE
    f = pvb.compare(LIVE, rows, broker, dropped=xom)
    assert f.severity is Severity.WARN and "not tracked (by design)" in f.headline


def test_ids_inside_the_tolerance_are_listed_but_do_not_fail():
    """Must-survive control: a gap within the tolerance is measured, not a finding."""
    rows, broker = _long_and_short(10_100, 10_000)
    f = pvb.compare(BPAPER, rows, broker)
    assert f.measured["value_mismatch"] == ["L/BUY: ledger 10100c broker 10000c"]
    assert f.severity is Severity.OK


# ── #2509 round 3 (ADJUDICATION_R3): the identity takes no account read ─────
#
# Round 2 judged the identity only when the positions read and the account read agreed.
# That precondition shared our side parse (tau), fell back to our own parse when market
# values were missing (OpenAI MEDIUM), and a persistent disagreement between the two
# endpoints blinded it (DeepSeek HIGH). The identity is now the ledger against the
# positions read's own market values, and the account read is its own finding, WARN at
# most, that never suppresses or downgrades the identity.

XYZ = BrokerPosition(contract_id="XYZ", side=Side.BUY, quantity=10, avg_entry_cents=10_000,
                     domain="equities", asset_class="us_equity", current_price_cents=10_000)  # fmt: skip
AFTER_THE_FILL = SimpleNamespace(cash_cents=900_000, equity_cents=1_000_000)
CAPTURED = REPO / "tests/fixtures/alpaca"


def _cents(dollars: str) -> int:
    return round(float(dollars) * 100)


def _repro_fill(held: bool) -> list[Any]:
    """repro_fill.py's input, through the probe's own run(): an empty ledger, a cash row
    of 1,000,000c written 5 minutes ago, and the account read taken after 10 x $100
    filled. ``held``: the fill landed before the positions read too, which then lists
    XYZ at Alpaca's own market value (100,000c)."""
    snap = _held((XYZ, "10", 100_000)) if held else _snap([])
    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger([]), sources=[(LIVE_ALPACA, lambda: snap)],
        balances=Balances({LIVE_ALPACA: 1_000_000}, age=timedelta(minutes=5)),
        equity_sources=[(LIVE_ALPACA, lambda: AFTER_THE_FILL)],
    )  # fmt: skip
    return run_probes([probe])[0].findings


def _entry(symbol: str, qty: str, side: str | None, price: str, mv: Any,
           asset_class: str = "us_equity") -> dict[str, Any]:  # fmt: skip
    """One GET /v2/positions entry in Alpaca's field names and string encoding, its
    market_value in Alpaca's own sign; ``side=None`` leaves the field out."""
    entry = {"symbol": symbol, "exchange": "NYSE", "asset_class": asset_class, "qty": qty,
             "side": side, "avg_entry_price": price, "current_price": price,
             "market_value": mv, "cost_basis": mv or "0", "unrealized_pl": "0"}  # fmt: skip
    if side is None:
        del entry["side"]
    return entry


def _acct(cash: str, equity: str) -> dict[str, Any]:
    return {"id": "a", "status": "ACTIVE", "cash": cash, "equity": equity}


def _alpaca_run(monkeypatch, positions: list[Any], account: dict[str, Any], rows: list[Any], *,
                live: bool = True, cash: int | None = None) -> list[Any]:  # fmt: skip
    """The probe's own default path through the REAL AlpacaClient parse of both bodies.
    Returns the account's findings, in order; ``rows`` are relabelled to its account."""
    from sibyl.exchanges.alpaca.client import AlpacaClient

    bodies = {"/v2/positions": positions, "/v2/account": account}
    monkeypatch.setattr(
        AlpacaClient, "_request", AsyncMock(side_effect=lambda method, path, **kw: bodies[path])
    )
    for var in ("PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID", "ALPACA_PAPER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    if live:
        monkeypatch.setenv("ALPACA_PAPER", "false")
    name = LIVE_ALPACA if live else BPAPER
    ledger = Ledger([SimpleNamespace(**{**vars(r), "account": name}) for r in rows])
    balances = Balances({} if cash is None else {name: cash}, age=timedelta(minutes=5))
    (result,) = run_probes([pvb.PositionsVsBrokerProbe(ledger=ledger, balances=balances)])
    assert result.error is None
    return [f for f in result.findings if f.headline.startswith(name)]


@pytest.mark.parametrize("live", [True, False], ids=["live", "paper"])
def test_the_captured_real_alpaca_pair_is_ok_through_the_real_parse_and_run(monkeypatch, live):
    """P2 against a REAL body (ADJUDICATION_R3 MUST 5): GET /v2/positions and GET
    /v2/account recorded 25 ms apart on 2026-08-19 (scripts/capture_alpaca_fixtures.py):
    18 holdings, 5 of them options and 3 short. Every short's market_value is negative and
    every long's >= 0, and equity less cash (468,589c) is their sum (468,588c) to 1c. The
    ledger is the one the reconciler writes from that parse (qty, mark x multiplier), so
    it is in sync: positions, identity, account value and cash row are all OK."""
    pos = json.loads((CAPTURED / "positions.json").read_text())
    acc = json.loads((CAPTURED / "account.json").read_text())
    shorts = [p for p in pos["body"] if p["side"] == "short"]
    assert len(pos["body"]) == 18 and len(shorts) == 3
    assert all(float(p["market_value"]) < 0 for p in shorts)
    assert all(float(p["market_value"]) >= 0 for p in pos["body"] if p["side"] == "long")
    rows = [_row(p.contract_id, pvb._side(p), int(p.quantity),
                 int(p.current_price_cents or 0) * int(p.multiplier or 1))
            for p in _alpaca_snap(pos["body"]).positions]  # fmt: skip
    findings = _alpaca_run(monkeypatch, pos["body"], acc["body"], rows, live=live,
                           cash=_cents(acc["body"]["cash"]))  # fmt: skip
    assert [f.severity for f in findings] == [Severity.OK] * 4
    _, identity, agree, _ = findings
    assert identity.measured["positions_read_value_cents"] == 468_588
    assert identity.measured["ledger_value_cents"] == 468_597  # the parse's rounded marks
    assert identity.measured["identity_gap_cents"] == 9
    assert identity.measured["side_disagrees"] == identity.measured["untracked"] == []
    assert agree.measured["account_value_cents"] == 9_712_988 - 9_244_399 == 468_589
    assert agree.measured["reads_gap_cents"] == 1


def test_a_fill_between_the_reads_is_an_account_value_warn_and_the_identity_is_ok():
    """repro_fill.py (OpenAI MEDIUM, round 2): the fill landed after the positions read.
    At 5f6dde984: CRITICAL (gap -100,000c); at b1863a660: WARN "not judged". The identity
    takes neither cash nor equity, so it is judged, and OK; the account read's 100,000c
    of positions the positions read did not list is the account-value WARN."""
    positions, identity, agree, cash = _repro_fill(held=False)
    assert [f.severity for f in (positions, identity, agree, cash)] == [
        Severity.OK, Severity.OK, Severity.WARN, Severity.WARN
    ]  # fmt: skip
    assert identity.measured["identity_gap_cents"] == 0
    assert agree.headline.startswith(
        f"{LIVE_ALPACA}: the broker's two reads disagree: a move between them, or value "
        "outside /v2/positions"
    )
    assert (agree.measured["positions_read_value_cents"], agree.measured["account_value_cents"]) == (
        0, 100_000
    )  # fmt: skip
    assert agree.measured["reads_gap_cents"] == 100_000
    assert "positions read 0c" in agree.headline and "account read 100000c" in agree.headline


def test_a_ledger_error_beside_a_still_account_stays_critical_on_real_capital():
    """Must-stay-CRITICAL control, repro_fill.py's second case: the fill landed BEFORE the
    positions read, so both reads hold it and agree. The ledger lacks it: a real error."""
    positions, identity, agree, _ = _repro_fill(held=True)
    assert positions.severity is identity.severity is Severity.CRITICAL
    assert identity.measured["identity_gap_cents"] == -100_000
    assert agree.severity is Severity.OK and agree.measured["reads_gap_cents"] == 0


@pytest.mark.parametrize(
    ("held", "identity_severity", "agree_severity"),
    [(False, Severity.OK, Severity.WARN), (True, Severity.CRITICAL, Severity.OK)],
    ids=["fill-after", "still"],
)  # fmt: skip
def test_the_fill_through_the_real_alpaca_parse_on_real_capital(
    monkeypatch, held, identity_severity, agree_severity
):
    """The same two cases through the default path and the REAL AlpacaClient parse."""
    body = [_entry("XYZ", "10", "long", "100", "1000")] if held else []
    findings = _alpaca_run(monkeypatch, body, _acct("9000", "10000"), [], cash=1_000_000)
    _, identity, agree, cash = findings
    assert identity.severity is identity_severity and agree.severity is agree_severity
    assert identity.measured["positions_read_value_cents"] == (100_000 if held else 0)
    assert cash.severity is Severity.WARN


def test_a_positions_body_without_a_side_is_that_accounts_error_not_a_mis_signed_row(monkeypatch):
    """tau's repro through the real parse (MUST 4, 5): a short leg whose entry carries no
    ``side``. ``from_api`` read it as "long", so the ledger AND the round-2 precondition
    took it as a long, and the identity said "not judged". Now the read fails: the
    account's positions and identity are ERROR, and nothing is valued with a guessed sign.
    The account read still judges the cash row."""
    leg = _entry("XYZ", "-1", None, "1000", "-1000", "us_option")
    findings = _alpaca_run(monkeypatch, [leg], _acct("10000", "9000"),
                           [_row("XYZ", "BUY", 1, 100_000)], cash=1_000_000)  # fmt: skip
    positions, unread, cash = findings
    assert positions.severity is unread.severity is Severity.ERROR
    assert "ValueError" in positions.headline and "side" in positions.headline
    assert unread.measured["identity_compared"] == 0
    assert cash.severity is Severity.OK


def test_a_side_in_capitals_is_read_as_that_side_not_its_opposite(monkeypatch):
    """MUST 4: the side is case-insensitive. At b1863a660 anything but exactly "long" was
    SELL, so "LONG" filed a long as a short: two ids at the positions check, and a value
    of the wrong sign. Read as long, the account is in sync."""
    body = [_entry("XYZ", "10", "LONG", "100", "1000")]
    findings = _alpaca_run(monkeypatch, body, _acct("900", "1900"), [_row("XYZ", "BUY", 10, 10_000)],
                           cash=90_000)  # fmt: skip
    assert [f.severity for f in findings] == [Severity.OK] * 4
    assert findings[0].measured["only_at_broker"] == []


@pytest.mark.parametrize(("live", "severity"), [(True, Severity.ERROR), (False, Severity.WARN)])
def test_openais_unvalued_holding_blinds_the_identity_never_not_judged(monkeypatch, live, severity):
    """OpenAI MEDIUM (repro_openai.py): one long crypto holding priced below a cent
    (0.014), its market_value null, so the parse and the ledger share a lossy 1c mark. At
    b1863a660 the parsed basis made it WARN "not judged"; at 5f6dde984, CRITICAL. With no
    parsed fallback, the identity is blind: the unpriced-row convention, naming it. The
    account value cannot be compared without the market values either."""
    body = [_entry("XYZUSD", "1000", "long", "0.014", None, "crypto")]
    findings = _alpaca_run(monkeypatch, body, _acct("100", "114"),
                           [_row("XYZUSD", "BUY", 1000, 1)], live=live, cash=10_000)  # fmt: skip
    positions, identity, cash = findings
    assert positions.severity is Severity.OK
    assert identity.severity is severity
    assert identity.measured["unvalued"] == ["XYZUSD/BUY"] and "XYZUSD/BUY" in identity.headline
    assert "not judged" not in identity.headline
    assert cash.severity is Severity.OK


def test_openais_control_with_a_market_value_is_critical_on_real_capital(monkeypatch):
    """The same holding with Alpaca's market_value ("14"): 1,400c against the ledger's
    1,000c, a 400c gap past the 100c floor that compare() cannot see (its two sides share
    the 1c mark). The reads agree."""
    body = [_entry("XYZUSD", "1000", "long", "0.014", "14", "crypto")]
    findings = _alpaca_run(monkeypatch, body, _acct("100", "114"),
                           [_row("XYZUSD", "BUY", 1000, 1)], cash=10_000)  # fmt: skip
    positions, identity, agree, _ = findings
    assert positions.severity is agree.severity is Severity.OK
    assert identity.severity is Severity.CRITICAL
    assert identity.measured["identity_gap_cents"] == -400


@pytest.mark.parametrize("case", ["sub-cent price", "short stored as long"])
def test_a_persistent_endpoint_disagreement_never_hides_a_ledger_error(monkeypatch, case):
    """DeepSeek HIGH: Alpaca's account read values the positions 5,000c above its own
    positions read (value outside /v2/positions), every run. At b1863a660 that made the
    identity "not judged" for good, hiding any ledger error. Now the disagreement is the
    account-value WARN, and the ledger error beside it is still CRITICAL on live:."""
    if case == "sub-cent price":
        body = [_entry("XYZUSD", "1000", "long", "0.014", "14", "crypto")]
        rows, account, gap = [_row("XYZUSD", "BUY", 1000, 1)], _acct("100", "164"), -400
    else:
        body = json.loads(ALPACA_FX.read_text())["v2_positions"]
        rows, _, _, _ = _alpaca_world()
        next(r for r in rows if r.side == "SELL").side = "BUY"
        account, gap = _acct("97245.95", "98355.59"), 2 * 7_800
    findings = _alpaca_run(monkeypatch, body, account, rows)
    _, identity, agree, _ = findings
    assert identity.severity is Severity.CRITICAL
    assert identity.measured["identity_gap_cents"] == gap
    assert agree.severity is Severity.WARN and agree.measured["reads_gap_cents"] == 5_000


@pytest.mark.parametrize("cash", ["5000", "4900"], ids=["still", "1-share-bought-between"])
def test_staleness_inside_the_bound_plus_a_move_between_the_reads_is_not_critical(
    monkeypatch, cash
):
    """The reviewer's H1 (repro_r3.py): a ledger mark 1.5% below the broker's (inside the
    2% bound, compare() OK) and one share bought between the positions read and the
    account read. At b1863a660 the move pushed the identity to -25,000c, CRITICAL. The
    move no longer enters it: -15,000c, OK; the reads differ by 10,000c, inside the bound."""
    body = [_entry("XYZ", "100", "long", "100", "10000")]
    findings = _alpaca_run(monkeypatch, body, _acct(cash, "15000"),
                           [_row("XYZ", "BUY", 100, 9_850)], cash=_cents(cash))  # fmt: skip
    positions, identity, agree, _ = findings
    assert Severity.CRITICAL not in [f.severity for f in findings]
    assert positions.severity is identity.severity is agree.severity is Severity.OK
    assert identity.measured["identity_gap_cents"] == -15_000
    assert agree.measured["reads_gap_cents"] == (0 if cash == "5000" else 10_000)


def test_a_kept_fractional_holding_is_not_a_daily_critical_through_the_real_parse(monkeypatch):
    """The reviewer's H2 (repro_r3.py), on live:: 10.4 sh is kept as 10 and the ledger
    holds 10; compare() is OK. At b1863a660 the identity was CRITICAL (-4,000c) every day."""
    body = [_entry("XYZ", "10.4", "long", "100", "1040")]
    findings = _alpaca_run(monkeypatch, body, _acct("50", "1090"),
                           [_row("XYZ", "BUY", 10, 10_000)], cash=5_000)  # fmt: skip
    assert [f.severity for f in findings] == [Severity.OK] * 4
    identity = findings[1]
    assert identity.measured["untracked"] == ["XYZ/BUY 10.4, 10 kept: 4000c"]
    assert "XYZ/BUY 10.4" in identity.headline and "4000c" in identity.headline


@pytest.mark.parametrize(
    ("off", "severity"),
    [(2_431, Severity.OK), (2_432, Severity.WARN), (-2_431, Severity.OK), (-2_432, Severity.WARN)],
)  # fmt: skip
def test_the_account_value_bound_is_inclusive_and_never_critical(off, severity):
    """MUST 2's bound, pinned from both sides on live:: the account read's equity less
    its cash may differ from the positions read's market values by the identity's own
    tolerance (2,431c) and agree; 1c more is the WARN, on real capital too."""
    _, _, _, account = _alpaca_world()
    moved = _account(account.cash_cents - off, account.equity_cents)
    f = pvb.compare_reads(LIVE_ALPACA, _alpaca_snap(), moved)
    assert f.measured["reads_gap_cents"] == off
    assert f.measured["reads_tolerance_cents"] == 2_431
    assert f.severity is severity


@pytest.mark.parametrize(
    ("off", "severity"),
    [(2_431, Severity.OK), (2_432, Severity.CRITICAL), (-2_431, Severity.OK), (-2_432, Severity.CRITICAL)],
)  # fmt: skip
def test_the_identity_bound_holds_whatever_the_account_read_says(off, severity):
    """MUST 2: the account read never suppresses or downgrades the identity. Through run()
    on live:, the account read is 5,000c off the positions read (the WARN), and a ledger
    mark off by ``off`` is judged against the identity's own bound, as with no account."""
    rows, _, _, account = _alpaca_world()
    rows = [SimpleNamespace(**{**vars(r), "account": LIVE_ALPACA}) for r in rows]
    next(r for r in rows if r.contract_id == "SPY261023P00745000").mark_cents += off
    probe = pvb.PositionsVsBrokerProbe(
        ledger=Ledger(rows), sources=[(LIVE_ALPACA, _alpaca_snap)],
        balances=Balances({LIVE_ALPACA: account.cash_cents - 5_000}),
        equity_sources=[(LIVE_ALPACA, lambda: _account(account.cash_cents - 5_000, account.equity_cents))],
    )  # fmt: skip
    _, identity, agree, _ = run_probes([probe])[0].findings
    assert identity.measured["identity_gap_cents"] == off
    assert identity.severity is severity
    assert agree.severity is Severity.WARN and agree.measured["reads_gap_cents"] == 5_000


def _with_xom() -> PositionsSnapshot:
    """The recorded body plus 0.3 XOM ($33.72), which the int parse drops."""
    body = json.loads(ALPACA_FX.read_text())["v2_positions"]
    return _alpaca_snap([*body, _entry("XOM", "0.3", "long", "112.4", "33.72")])


def test_an_untracked_sub_share_holding_is_an_explained_term_not_a_daily_critical():
    """GLM MEDIUM, Kimi LOW (round 2): live: holds 0.3 XOM ($33.72), which the int parse
    drops and the ledger never writes. It counts at Alpaca's own value, named."""
    rows, _, _, _ = _alpaca_world()
    f = pvb.compare_equity(LIVE_ALPACA, rows, _with_xom())
    assert f.severity is Severity.OK
    assert (f.measured["untracked_value_cents"], f.measured["identity_gap_cents"]) == (3_372, 0)
    assert f.measured["untracked"] == ["XOM/BUY 0.3: 3372c"]
    assert "3372c" in f.headline and "XOM/BUY 0.3" in f.headline


def test_a_dropped_holding_the_ledger_holds_a_row_for_is_not_explained():
    """Control: a dropped holding with a ledger row is valued by that row (the positions
    finding names it CRITICAL). Adding its market value as well would count it twice."""
    rows, _, _, _ = _alpaca_world()
    row = _row("XOM", "BUY", 1, 11_240)
    f = pvb.compare_equity(LIVE_ALPACA, [*rows, row], _with_xom())
    assert f.measured["untracked_value_cents"] == 0 and f.measured["untracked"] == []
    assert f.measured["identity_gap_cents"] == 11_240 - 3_372
    assert f.severity is Severity.CRITICAL


def test_reads_that_disagree_leave_a_matching_identity_ok():
    """Round 2 left this "not judged": the positions read missed a 5,000c holding the
    account read holds. The identity (the ledger against the positions read) matches and
    is OK; the account value is the WARN."""
    rows, _, _, account = _alpaca_world()
    snap = _alpaca_snap()
    moved = _account(account.cash_cents - 5_000, account.equity_cents)
    assert pvb.compare_equity(LIVE_ALPACA, rows, snap).severity is Severity.OK
    agree = pvb.compare_reads(LIVE_ALPACA, snap, moved)
    assert agree is not None and agree.severity is Severity.WARN
    assert agree.measured["reads_gap_cents"] == 5_000


def test_the_account_value_is_not_compared_without_market_values():
    """With the identity blind (it names why), the account value has nothing to compare."""
    _, broker, _, account = _alpaca_world()
    assert pvb.compare_reads(LIVE_ALPACA, _snap(broker), account) is None
