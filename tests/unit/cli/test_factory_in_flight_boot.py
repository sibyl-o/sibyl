"""No paper book boots while an operator action is in flight (#2358 round 4, ruling (e)).

The restatement writes the ledger first and the checkpoint after. Between the two, the
ledger holds checkpoint-keyed rows (a restatement ``<settle>:venue_restatement``, a
bankroll re-seed ``_BANKROLL_``) the checkpoint has not booked. A book started there
trades on a half-done checkpoint, and the runbook's "keep the unit stopped" cannot stop a
reboot. ``_restore_checkpoint`` now refuses the boot.

The ledger read is the targeted ``paper_ledger.checkpoint_keyed_keys``. The conftest
seals it to "no rows" on the ambient pool, so every test here patches it with the rows
it means, and no test reaches a database.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

import sibyl.learning.paper_ledger as pl
from sibyl.cli.factory import (
    InFlightActionRefusesBoot,
    _refuse_boot_while_an_action_is_in_flight,
    _restore_checkpoint,
)
from sibyl.execution.live_trader import LiveTraderConfig
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.risk.risk_manager import RiskManager

BANKROLL = 100_000
RESTATEMENT = "weather_ensemble:s1:venue_restatement"
DEPOSIT = "weather_ensemble:bankroll_reseed:restate-2358"


class _StubExecutor:
    def restore_tracked_orders(self, orders: dict) -> int:
        return len(orders)


class _StubClient:
    """Not a PaperMarketClient, so the position-sync branches are skipped."""


def _ledger(monkeypatch, keys: set[str], seen: list | None = None) -> None:
    def keyed(domain, *, account="paper", db=None):
        if seen is not None:
            seen.append((domain, account))
        return set(keys)

    monkeypatch.setattr(pl, "checkpoint_keyed_keys", keyed)


def _checkpoint(
    path: Path, *, booked: tuple[tuple[str, int], ...] = (), flat: bool = False
) -> PnLTracker:
    t = PnLTracker(initial_equity_cents=BANKROLL)
    if not flat:
        t.record_fill("KXHIGHNY-26SEP29-B80.5", Side.YES, 40, 5)
    for key, amount in booked:
        if key.endswith(":venue_restatement"):
            t.record_adjustment(amount, key=key)
        else:
            t.record_bankroll_reseed(amount, key=key)
    path.parent.mkdir(parents=True, exist_ok=True)
    t.save_checkpoint(path)
    return t


def _boot(tmp_path: Path, name: str, *, domain: str | None = "weather", paper: bool = True):
    cfg = LiveTraderConfig(
        mode="paper" if paper else "live", checkpoint_path=str(tmp_path / name), contract_ids=[]
    )
    risk = RiskManager(bankroll_cents=BANKROLL)
    tracker, _reg = _restore_checkpoint(
        cfg,
        PnLTracker(initial_equity_cents=BANKROLL),
        DrawdownMonitor(initial_equity_cents=BANKROLL),
        risk,
        _StubExecutor(),
        _StubClient(),
        paper,
        ledger_domain=domain,
    )
    return tracker, risk


@pytest.fixture(autouse=True)
def _no_ledger_legs(monkeypatch):
    # neither ledger leg (the canonical fold, the shadow healer) is under test here
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_CANONICAL", raising=False)
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)


ENS = "paper_weather_ensemble_state.json"
PW = "paper_state_weather_v2.json"
PW_RESTATEMENT = "weather:s1:venue_restatement"


def test_s1_the_ledger_ahead_refuses_under_the_books_own_ledger(tmp_path, monkeypatch):
    """S1: the ledger restated, the checkpoint not yet. Only the ledger shows it, read under
    the ENSEMBLE's own ledger domain. Resolving the boot domain first would read 'weather',
    paper-weather's ledger (round 4, A14: that wrong-book mutant survived every PR test)."""
    _checkpoint(tmp_path / ENS)
    seen: list = []
    _ledger(monkeypatch, {RESTATEMENT}, seen)
    with pytest.raises(InFlightActionRefusesBoot) as exc:
        _boot(tmp_path, ENS, domain="weather")
    assert seen == [("weather_ensemble", "paper")]
    msg = str(exc.value)
    assert RESTATEMENT in msg
    assert "Resume or finish the restatement action" in msg and "do not force-start" in msg


def _unreadable(monkeypatch, seen: list | None = None) -> None:
    import psycopg2

    def reader(domain, *, account="paper", db=None):
        if seen is not None:
            seen.append((domain, account))
        raise psycopg2.OperationalError("PG down")

    monkeypatch.setattr(pl, "checkpoint_keyed_keys", reader)


@pytest.mark.parametrize("ledger", ["readable", "unreadable"])
@pytest.mark.parametrize(
    ("state", "name", "booked", "keys"),
    [
        ("S2 ens: after CAS#1", ENS, ((RESTATEMENT, -1_000),), {RESTATEMENT}),
        ("S3 pw: after the re-baseline", PW, ((PW_RESTATEMENT, -1_000),), set()),
        ("S4 ens: the deposit row unbooked", ENS, ((RESTATEMENT, -1_000),), {RESTATEMENT, DEPOSIT}),
    ],
)
def test_s2_s3_s4_refuse_from_the_checkpoint_without_reading_the_ledger(
    tmp_path, monkeypatch, state, name, booked, keys, ledger
):
    """Round 4, A1: once the checkpoint has caught up (S2) or the ledger was re-baselined
    (S3), every keyed row is booked and the ledger side is blind; these books BOOTED while
    the plan said IN FLIGHT (33 of 454 sequences). The checkpoint says so without the
    ledger: restatements booked, no bankroll re-seed. So they refuse even when the ledger
    cannot be read."""
    _checkpoint(tmp_path / name, booked=booked)
    seen: list = []
    if ledger == "readable":
        _ledger(monkeypatch, keys, seen)
    else:
        _unreadable(monkeypatch, seen)
    with pytest.raises(InFlightActionRefusesBoot) as exc:
        _boot(tmp_path, name)
    assert seen == [], "the checkpoint side refuses before any ledger read"
    assert "has booked 1 restatement(s) and no bankroll re-seed" in str(exc.value)


def test_s1_with_an_unreadable_ledger_boots_with_an_error(tmp_path, monkeypatch, caplog):
    """The one window left (ruled: fail open). At S1 only the ledger shows the action, and
    a driver error cannot tell it from an empty ledger; failing closed would hold every
    paper book down through any PG outage at boot."""
    _checkpoint(tmp_path / ENS)
    _unreadable(monkeypatch)
    with caplog.at_level(logging.ERROR, logger="sibyl.cli.factory"):
        tracker, _risk = _boot(tmp_path, ENS)
    assert tracker.open_position_ids, "the book booted from its checkpoint"
    assert any("fail-open" in r.getMessage() for r in caplog.records)


def test_only_a_driver_error_fails_open(tmp_path, monkeypatch):
    """Anything but a database driver error is a bug in the check, and raises."""
    _checkpoint(tmp_path / ENS)

    def broken(domain, *, account="paper", db=None):
        raise KeyError("a bug, not an outage")

    monkeypatch.setattr(pl, "checkpoint_keyed_keys", broken)
    with pytest.raises(KeyError):
        _boot(tmp_path, ENS)


@pytest.mark.parametrize("checkpoint", ["present", "lost"])
def test_a_live_book_is_not_checked(tmp_path, monkeypatch, checkpoint):
    """Round 4, A4: the design scopes the check to paper books, on both boot paths."""
    if checkpoint == "present":
        _checkpoint(tmp_path / ENS, booked=((RESTATEMENT, -1_000),))
    seen: list = []
    _ledger(monkeypatch, {RESTATEMENT, DEPOSIT}, seen)
    _boot(tmp_path, ENS, paper=False)
    assert seen == []


def test_after_the_action_completes_the_book_boots(tmp_path, monkeypatch):
    name = "paper_weather_ensemble_state.json"
    _checkpoint(tmp_path / name, booked=((RESTATEMENT, -1_000), (DEPOSIT, -100)))
    _ledger(monkeypatch, {RESTATEMENT, DEPOSIT})
    tracker, _risk = _boot(tmp_path, name)
    assert set(tracker.applied_adjustment_keys) == {RESTATEMENT, DEPOSIT}


def test_a_lost_checkpoint_refuses_to_boot_over_the_actions_rows(tmp_path, monkeypatch):
    """F2's lost-checkpoint form: a fresh tracker books nothing, so a ledger holding the
    action's deposit row refuses the boot instead of the book trading fresh over it. The
    message names the loss and the remedy (round 4, A9)."""
    _ledger(monkeypatch, {DEPOSIT})
    with pytest.raises(InFlightActionRefusesBoot) as exc:
        _boot(tmp_path, ENS)  # no file at that path
    msg = str(exc.value)
    assert "(its checkpoint is missing)" in msg
    assert "restore the NEWEST checkpoint taken after the action completed" in msg
    assert "never a pre-action backup once the book has traded" in msg
    assert "Never delete the ledger's _BANKROLL_ rows" in msg


def test_a_flat_paper_weather_is_checked_under_the_domain_it_boots_for(tmp_path, monkeypatch):
    """paper-weather's checkpoint name yields no ledger book (the healer skips it for that
    reason), so a stem-only check never saw its rows. A FLAT book has no open position to
    resolve from either: the check falls back to the domain the factory boots it for."""
    name = "paper_state_weather_v2.json"
    _checkpoint(tmp_path / name, flat=True)
    seen: list = []
    _ledger(monkeypatch, {"weather:bankroll_reseed:restate-2358"}, seen)
    with pytest.raises(InFlightActionRefusesBoot):
        _boot(tmp_path, name, domain="weather")
    assert seen == [("weather", "paper")]


def test_paper_weather_with_a_position_resolves_from_the_position(tmp_path, monkeypatch):
    """With an open position the book resolves from its ticker, as the producers tag it,
    even with no domain passed."""
    name = "paper_state_weather_v2.json"
    _checkpoint(tmp_path / name)
    seen: list = []
    _ledger(monkeypatch, {"weather:bankroll_reseed:restate-2358"}, seen)
    with pytest.raises(InFlightActionRefusesBoot):
        _boot(tmp_path, name, domain=None)
    assert seen == [("weather", "paper")]


def _restored_state(tmp_path: Path, name: str, domain: str | None) -> tuple[dict, dict]:
    """What a restore produced: the tracker as it would save, and the kill switch. The one
    field that differs by construction between two saves, the save-time ``ts`` stamped on
    each ``pnl_history`` entry, is dropped; everything else must match."""
    tracker, risk = _boot(tmp_path, name, domain=domain)
    out = tmp_path / f"{name}.restored"
    tracker.save_checkpoint(out, kill_switch_state=risk.kill_switch.snapshot_state())
    saved = json.loads(out.read_text())
    saved["pnl_history"] = [
        {k: v for k, v in point.items() if k != "ts"} for point in saved.get("pnl_history", [])
    ]
    return saved, risk.kill_switch.snapshot_state()


@pytest.mark.parametrize(
    ("name", "domain"),
    [
        ("paper_crypto_state.json", "crypto"),
        ("paper_mlb_state.json", "mlb"),
        ("paper_nfl_state.json", "nfl"),
        ("paper_nhl_state.json", "nhl"),
        ("paper_economics_state.json", "economics"),
        ("paper_futures_state.json", "futures"),
        ("paper_equities_250d_state.json", "equities"),
        ("paper_weather_ensemble_state.json", "weather"),
        ("paper_state_weather_v2.json", "weather"),
        ("paper_state.json", "equities"),
    ],
)
def test_control_a_book_with_no_keyed_rows_restores_exactly_as_before(
    tmp_path, monkeypatch, name, domain
):
    """CONTROL (tau's ruling): with no checkpoint-keyed rows, the restore is identical to the
    one without the check (every field but the save-time stamps), for every kind of paper book the factory builds. Other
    rows in the ledger are not read at all: the check is a targeted query."""
    _checkpoint(tmp_path / name)
    _ledger(monkeypatch, set())
    with_check = _restored_state(tmp_path, name, domain)
    monkeypatch.setattr(
        "sibyl.cli.factory._refuse_boot_while_an_action_is_in_flight", lambda *a, **k: None
    )
    without_check = _restored_state(tmp_path, name, domain)
    assert with_check == without_check


def test_a_non_paper_checkpoint_with_no_domain_is_not_checked(monkeypatch):
    seen: list = []
    _ledger(monkeypatch, {DEPOSIT}, seen)
    cfg = LiveTraderConfig(mode="live", checkpoint_path="data/live_state.json", contract_ids=[])
    _refuse_boot_while_an_action_is_in_flight(cfg, PnLTracker(initial_equity_cents=BANKROLL))
    assert seen == []
