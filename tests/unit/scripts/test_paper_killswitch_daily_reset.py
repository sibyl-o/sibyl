"""#2374: the daily kill-switch reset finds each book from the unit that RUNS it.

The weather ensemble tripped on 2026-10-04 (drawdown 17.67% over 15%) and nothing
could clear it: the reset looked for ``data/paper_{domain}_state.json`` and would have
stopped ``sibyl-paper-{domain}.service``. Two books run ``--domain weather``. Their
checkpoints are ``data/paper_state_weather_v2.json`` and
``data/paper_weather_ensemble_state.json`` (each named in its own config), and the
ensemble's unit is ``sibyl-paper-weather-ensemble.service``. The futures commodity
book had the same gap.

These tests drive the REAL script. ``systemctl`` is a stand-in: ``show`` answers from a
table of units, and ``run`` records stops and starts. Configs and checkpoints live
in a tmp working directory. The ensemble fixture copies the shape and the values of
gmk's ``data/paper_weather_ensemble_state.json`` as read (read-only) at
2026-10-06T22:21Z.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import shlex
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.civil import Basis, civil_day
from sibyl.learning.paper_ledger import LedgerEvent, fold_to_tracker
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.reality.determination_store import VenueVerdicts
from sibyl.risk.kill_switch import _DOMAIN_BASIS

_REPO = Path(__file__).resolve().parents[3]


def _mod():
    scripts = str(_REPO / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module("paper_killswitch_daily_reset")


M = _mod()


@pytest.fixture(autouse=True)
def _private_inflight_record(tmp_path, monkeypatch):
    """Each test's own in-flight record: never the worktree's data/, which xdist workers
    would share."""
    # raising=False: a sweep swaps in OLD scripts that have no record, and those must
    # fail on behaviour, not on this fixture
    monkeypatch.setattr(M, "INFLIGHT_PATH", tmp_path / "inflight.json", raising=False)


#: 2026-10-06 18:30 EDT: the ensemble's KALSHI_ET day is the 6th, two days past its trip.
NOW = datetime(2026, 10, 6, 22, 30, tzinfo=UTC)
TODAY_ET = "2026-10-06@KALSHI_ET"
ENSEMBLE = "sibyl-paper-weather-ensemble.service"
WEATHER = "sibyl-paper-weather.service"
COMMODITY = "sibyl-paper-futures-commodity.service"

#: gmk, data/paper_weather_ensemble_state.json at 2026-10-06T22:21Z (read-only).
ENSEMBLE_KS = {
    "triggered": True,
    "trigger_reason": "drawdown",
    "peak_equity_cents": 101728,
    "current_equity_cents": 83753,
    "day_start_equity_cents": 87154,
    "current_day": "2026-10-04@KALSHI_ET",
    "consecutive_errors": 0,
}
ENSEMBLE_DD = {
    "peak_equity_cents": 103367,
    "current_equity_cents": 88589,
    "max_drawdown_pct": 0.75789,
    "last_day_equity": 88589,
}


def ensemble_checkpoint(**ks_overrides) -> dict:
    """The ensemble's checkpoint, every top-level key the real file carries."""
    return {
        "initial_equity_cents": -117644,
        "cash_cents": 88589,
        "realized_pnl_cents": 206233,
        "unrealized_pnl_cents": 0,
        "day_start_equity_cents": 100000,
        "trade_count": 412,
        "winning_trades": 201,
        "cumulative_fees_cents": 3120,
        "positions": {},
        "start_time": "2026-09-28T11:02:41+00:00",
        "pnl_history": [
            {"ts": "2026-10-04T11:30:00+00:00", "equity_cents": 84012},
            {"ts": "2026-10-04T11:33:14+00:00", "equity_cents": 83753},
        ],
        "kill_switch": {**ENSEMBLE_KS, **ks_overrides},
        "drawdown": dict(ENSEMBLE_DD),
        "tracked_orders": [],
        "applied_adjustment_keys": ["restate:KXHIGHCHI-26OCT01-B75.5", "seed:2026-09-28"],
    }


def exec_start(config: str, domain: str, *extra: str) -> str:
    """`systemctl show -p ExecStart`, in systemd's own format."""
    argv = ["/home/sibyl/sibyl/.venv/bin/sibyl", "run", "--paper", "--config", config]
    argv += [*extra, "--domain", domain, "--yes"]
    return (
        f"{{ path=/home/sibyl/sibyl/.venv/bin/sibyl ; argv[]={shlex.join(argv)} ; "
        "ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }"
    )


class Host:
    """A tmp working directory with configs and checkpoints, and a systemctl stand-in.

    `run` answers like systemctl: a stop leaves the unit inactive and a start leaves it
    active, unless a test says otherwise (`stop_rc`, `after_stop`, `start_rc`,
    `after_start`, per unit), and `on_stop` runs what the trader does on its way down.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "data").mkdir(parents=True, exist_ok=True)
        self.units: dict[str, dict[str, str]] = {}
        self.calls: list[list[str]] = []
        self.stop_rc: dict[str, int] = {}
        self.after_stop: dict[str, str] = {}
        self.start_rc: dict[str, int] = {}
        self.after_start: dict[str, str] = {}
        self.on_stop: dict[str, object] = {}
        self.start_raises: set[str] = set()

    def book(
        self,
        unit: str,
        *,
        domain: str,
        config: str,
        checkpoint: str | None,
        state: dict | None = None,
        active: bool = True,
        active_state: str | None = None,
        config_extra: str = "",
        extra_args: tuple[str, ...] = (),
    ) -> None:
        cfg = self.root / config
        cfg.parent.mkdir(parents=True, exist_ok=True)
        body = config_extra
        if checkpoint is not None:
            body += f'[trader]\ncheckpoint_path = "{checkpoint}"\n'
        cfg.write_text(body)
        if checkpoint is not None and state is not None:
            (self.root / checkpoint).write_text(json.dumps(state, indent=2))
        self.units[unit] = {
            "LoadState": "loaded",
            "ActiveState": active_state or ("active" if active else "inactive"),
            "WorkingDirectory": str(self.root),
            "ExecStart": exec_start(config, domain, *extra_args),
        }

    def show(self, unit: str) -> dict[str, str]:
        return dict(self.units.get(unit, {"LoadState": "not-found", "ActiveState": "inactive"}))

    def run(self, argv, **_kw):
        self.calls.append(list(argv))
        verb, unit = argv[2], argv[3]
        if verb == "stop":
            if unit in self.on_stop:
                self.on_stop[unit]()
            self.units[unit]["ActiveState"] = self.after_stop.get(unit, "inactive")
            rc = self.stop_rc.get(unit, 0)
        else:
            if unit in self.start_raises:
                raise OSError(f"injected: cannot start {unit}")
            self.units[unit]["ActiveState"] = self.after_start.get(unit, "active")
            rc = self.start_rc.get(unit, 0)
        return subprocess.CompletedProcess(argv, rc, "", "")

    def read(self, checkpoint: str) -> dict:
        return json.loads((self.root / checkpoint).read_text())

    def main(self, *argv: str, now: datetime = NOW) -> int:
        return M.main(list(argv), now=now, show=self.show, run=self.run)


def ensemble_host(tmp_path: Path, **kw) -> Host:
    """The two weather books, as gmk runs them (ExecStart and config paths)."""
    h = Host(tmp_path)
    h.book(
        ENSEMBLE,
        domain="weather",
        config="etc/paper_weather_ensemble.toml",
        checkpoint="data/paper_weather_ensemble_state.json",
        state=ensemble_checkpoint(),
        extra_args=("--strategy", "weather_ensemble"),
        **kw,
    )
    h.book(
        WEATHER,
        domain="weather",
        config="etc/paper_weather.toml",
        checkpoint="data/paper_state_weather_v2.json",
        state=ensemble_checkpoint(triggered=False, current_day=TODAY_ET),
    )
    return h


def fill_rest(h: Host) -> Host:
    """Every other book unit, as the repo runs it, with no checkpoint: nothing to do."""
    for unit in M.BOOK_UNITS:
        if unit not in h.units:
            domain = M._flag(_repo_unit_argv(unit), "--domain")
            h.book(unit, domain=domain, config=f"etc/{unit}.toml", checkpoint=None)
    return h


def _located(h: Host, unit: str):
    return M.locate(unit, h.show)


# ── locating a book from what its unit runs ─────────────────────────────────────────────


def test_each_weather_book_is_found_at_the_checkpoint_its_own_config_names(tmp_path):
    """Two units, one domain, two checkpoints: the domain names neither."""
    h = ensemble_host(tmp_path)
    ens, wx = _located(h, ENSEMBLE), _located(h, WEATHER)
    assert ens.checkpoint == tmp_path / "data/paper_weather_ensemble_state.json"
    assert wx.checkpoint == tmp_path / "data/paper_state_weather_v2.json"
    assert ens.domain == wx.domain == "weather"
    assert ens.basis is wx.basis is Basis.KALSHI_ET
    assert ens.config == tmp_path / "etc/paper_weather_ensemble.toml"


def test_the_futures_commodity_book_is_found_too(tmp_path):
    h = Host(tmp_path)
    h.book(
        COMMODITY,
        domain="futures",
        config="configs/paper_futures_commodity.toml",
        checkpoint="data/paper_futures_commodity_state.json",
        state=ensemble_checkpoint(current_day="2026-10-05@CME_TRADE_DATE"),
        extra_args=("--strategy", "futures", "--exchange", "ibkr"),
    )
    book = _located(h, COMMODITY)
    assert book.checkpoint == tmp_path / "data/paper_futures_commodity_state.json"
    assert book.basis is Basis.CME_TRADE_DATE


def test_an_absolute_config_and_checkpoint_are_taken_as_they_are(tmp_path):
    """`/etc/sibyl/...` on gmk: not re-anchored under the working directory."""
    h = Host(tmp_path / "wd")
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "c.toml").write_text(f'[trader]\ncheckpoint_path = "{other / "cp.json"}"\n')
    h.units[ENSEMBLE] = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "WorkingDirectory": str(tmp_path / "wd"),
        "ExecStart": exec_start(str(other / "c.toml"), "weather"),
    }
    book = _located(h, ENSEMBLE)
    assert book.config == other / "c.toml"
    assert book.checkpoint == other / "cp.json"


def test_a_declared_day_basis_wins_over_the_domain_table(tmp_path):
    """The book's own switch takes `[risk] day_basis` first (risk_manager.py), so the
    reset must clear it on that calendar, not the domain's."""
    h = Host(tmp_path)
    h.book(
        ENSEMBLE,
        domain="weather",
        config="c.toml",
        checkpoint="data/e.json",
        config_extra='[risk]\nday_basis = "VENUE_UTC"\n\n',
    )
    assert _located(h, ENSEMBLE).basis is Basis.VENUE_UTC
    # CONTROL: undeclared, the domain table decides.
    h.book(ENSEMBLE, domain="weather", config="c.toml", checkpoint="data/e.json")
    assert _located(h, ENSEMBLE).basis is Basis.KALSHI_ET


def test_the_config_flag_may_be_written_with_an_equals_sign(tmp_path):
    h = Host(tmp_path)
    h.book(ENSEMBLE, domain="weather", config="c.toml", checkpoint="data/e.json")
    h.units[ENSEMBLE]["ExecStart"] = h.units[ENSEMBLE]["ExecStart"].replace(
        "--config c.toml", "--config=c.toml"
    )
    assert _located(h, ENSEMBLE).config == tmp_path / "c.toml"


# ── the ensemble's halt, cleared ────────────────────────────────────────────────────────


def test_the_ensemble_halt_is_cleared_and_rebased_on_the_books_equity(tmp_path):
    """Peak, current and day-start all become the tracker's 88589: not the switch's stale
    83753 (the value at the trip), and not the old peak 101728, which would leave ~2%
    of headroom under the 15% threshold."""
    h = fill_rest(ensemble_host(tmp_path))
    assert h.main() == 0
    ks = h.read("data/paper_weather_ensemble_state.json")["kill_switch"]
    assert ks["triggered"] is False
    assert ks["peak_equity_cents"] == 88589
    assert ks["current_equity_cents"] == 88589
    assert ks["day_start_equity_cents"] == 88589
    assert ks["current_day"] == TODAY_ET
    dd = h.read("data/paper_weather_ensemble_state.json")["drawdown"]
    assert dd["peak_equity_cents"] == 88589
    assert dd["max_drawdown_pct"] == 0.0
    # its OWN unit was stopped and started, and only it
    assert h.calls == [
        ["systemctl", "--user", "stop", ENSEMBLE],
        ["systemctl", "--user", "start", ENSEMBLE],
    ]


def test_only_the_two_kill_switch_sections_are_rewritten(tmp_path):
    """Cash, initial equity, realized P&L, positions, the P&L history and the applied
    adjustment keys keep their values: no `_BANKROLL_` row is needed. A round trip
    through `PnLTracker.save_checkpoint` would append a P&L history snapshot."""
    h = fill_rest(ensemble_host(tmp_path))
    before = h.read("data/paper_weather_ensemble_state.json")
    assert h.main() == 0
    after = h.read("data/paper_weather_ensemble_state.json")
    assert list(after) == list(before), "the key set or order changed"
    for key in before:
        if key not in ("kill_switch", "drawdown"):
            assert after[key] == before[key], key
    assert after["kill_switch"] != before["kill_switch"]


def test_a_book_halted_today_is_left_alone_even_after_the_utc_date_rolls(tmp_path):
    """21:00 EDT on the 6th is already the 7th in UTC. The book halted on its own 6th is
    still inside that session: clearing it now is the original defect, not a fix."""
    h = fill_rest(Host(tmp_path))
    h.book(
        ENSEMBLE,
        domain="weather",
        config="c.toml",
        checkpoint="data/e.json",
        state=ensemble_checkpoint(current_day=TODAY_ET),
    )
    assert h.main(now=datetime(2026, 10, 7, 1, 0, tzinfo=UTC)) == 0
    assert h.read("data/e.json")["kill_switch"]["triggered"] is True
    assert h.calls == []


def test_a_legacy_untagged_day_key_is_left_alone(tmp_path):
    """The bare key is not comparable, so the script declines rather than clear a halt."""
    h = Host(tmp_path)
    h.book(
        ENSEMBLE,
        domain="weather",
        config="c.toml",
        checkpoint="data/e.json",
        state=ensemble_checkpoint(current_day="2026-10-04"),
    )
    h.main()
    assert h.read("data/e.json")["kill_switch"]["triggered"] is True


def test_the_futures_book_clears_on_its_own_calendar(tmp_path):
    """A CME trade date opens 17:00 CT the previous day: at 23:00Z on the 8th it is
    already the 9th for this book, while Eastern is still the 8th."""
    h = Host(tmp_path)
    h.book(
        COMMODITY,
        domain="futures",
        config="c.toml",
        checkpoint="data/f.json",
        state=ensemble_checkpoint(current_day="2026-09-08@CME_TRADE_DATE"),
    )
    h.main(now=datetime(2026, 9, 8, 23, 0, tzinfo=UTC))
    ks = h.read("data/f.json")["kill_switch"]
    assert ks["triggered"] is False
    assert ks["current_day"] == "2026-09-09@CME_TRADE_DATE"


def test_a_book_on_a_declared_calendar_is_reset_on_that_calendar(tmp_path):
    """A weather book whose config declares `[risk] day_basis = "VENUE_UTC"` keys its
    day in UTC. The switch built for the rebase must run on that calendar too, or the
    rebase refuses the UTC day key and the halt stays latched."""
    h = fill_rest(Host(tmp_path))
    h.book(
        ENSEMBLE,
        domain="weather",
        config="c.toml",
        checkpoint="data/e.json",
        state=ensemble_checkpoint(current_day="2026-10-04@VENUE_UTC"),
        config_extra='[risk]\nday_basis = "VENUE_UTC"\n\n',
    )
    assert h.main() == 0
    ks = h.read("data/e.json")["kill_switch"]
    assert ks["triggered"] is False
    assert ks["current_day"] == "2026-10-06@VENUE_UTC"


def test_a_book_with_no_positive_equity_is_refused_by_name_and_left_halted(tmp_path, caplog):
    """A rebase needs a positive equity to seed the peak; one with none is refused
    before anything is built, named, and the checkpoint is not touched."""
    h = fill_rest(Host(tmp_path))
    state = ensemble_checkpoint()
    state["realized_pnl_cents"] = 117644  # initial -117644 + realized 117644 = 0
    h.book(ENSEMBLE, domain="weather", config="c.toml", checkpoint="data/e.json", state=state)
    before = (tmp_path / "data/e.json").read_bytes()
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert any(
        r.getMessage().startswith(f"{ENSEMBLE}: refusing to reset with non-positive equity 0")
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
    assert (tmp_path / "data/e.json").read_bytes() == before
    assert h.calls == []


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_a_stopped_unit_is_not_reset_at_all(tmp_path, capsys, state):
    """sibyl-paper-crypto is INACTIVE on gmk (2026-10-06): stopped on purpose. Whoever
    stopped a book decides about it (round 1, F5): not reset, not started."""
    h = fill_rest(ensemble_host(tmp_path, active_state=state))
    before = (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes()
    assert h.main() == 0
    assert (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes() == before
    assert h.calls == []
    assert f"{ENSEMBLE}: nothing to do — unit {state}: not reset" in capsys.readouterr().out


@pytest.mark.parametrize("state", ["activating", "deactivating", "reloading"])
def test_a_unit_mid_transition_is_skipped_for_the_next_run(tmp_path, capsys, state):
    h = fill_rest(ensemble_host(tmp_path, active_state=state))
    before = (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes()
    assert h.main() == 0
    assert (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes() == before
    assert h.calls == []
    assert f"unit {state}: mid-transition, skipped; the next run retries" in capsys.readouterr().out


def test_the_decision_is_made_again_on_what_the_trader_left_at_stop(tmp_path):
    """The trader writes a final checkpoint on stop. If that one is no longer a halt
    to clear, nothing is written over it, and the unit still comes back up."""
    h = ensemble_host(tmp_path)
    cp = tmp_path / "data/paper_weather_ensemble_state.json"
    final = ensemble_checkpoint(triggered=False, current_day=TODAY_ET)

    h.on_stop[ENSEMBLE] = lambda: cp.write_text(json.dumps(final, indent=2))
    h.main()
    assert json.loads(cp.read_text()) == final
    assert h.calls[-1] == ["systemctl", "--user", "start", ENSEMBLE]


# ── dry run ─────────────────────────────────────────────────────────────────────────────


def test_a_dry_run_writes_nothing_stops_nothing_and_says_what_it_would_change(tmp_path, capsys):
    h = ensemble_host(tmp_path)
    cp = tmp_path / "data/paper_weather_ensemble_state.json"
    before = cp.read_bytes()
    h.main("--dry-run")
    assert cp.read_bytes() == before
    assert h.calls == []
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith(ENSEMBLE))
    for part in (
        "WOULD RESET (dry run)",
        "triggered True→False",
        "peak_equity_cents 101728→88589",
        "current_equity_cents 83753→88589",
        "day_start_equity_cents 87154→88589",
        "current_day 2026-10-04@KALSHI_ET→2026-10-06@KALSHI_ET",
        "drawdown peak_equity_cents 103367→88589",
        "seeded from the book's equity 88589",
        "trigger_reason 'drawdown'",
        "cash 88589→88589, unchanged: no _BANKROLL_ row",
        "would stop + start the unit",
        str(cp),
    ):
        assert part in line, (part, line)


def test_a_dry_run_names_every_book_it_would_leave_alone_and_why(tmp_path, capsys):
    h = ensemble_host(tmp_path)
    h.book("sibyl-paper-nfl.service", domain="nfl", config="etc/paper_nfl.toml", checkpoint=None)
    h.main("--dry-run")
    out = capsys.readouterr().out
    assert f"{WEATHER}: nothing to do — not triggered" in out
    assert "sibyl-paper-nfl.service: nothing to do — its config declares no checkpoint_path" in out


# ── a book that cannot be located is a named error ──────────────────────────────────────


def _break(h: Host, how: str) -> None:
    unit = h.units[ENSEMBLE]
    if how == "not-loaded":
        h.units[ENSEMBLE] = {"LoadState": "not-found", "ActiveState": "inactive"}
    elif how == "no-config":
        unit["ExecStart"] = unit["ExecStart"].replace(
            "--config etc/paper_weather_ensemble.toml ", ""
        )
    elif how == "no-domain":
        unit["ExecStart"] = unit["ExecStart"].replace("--domain weather ", "")
    elif how == "config-missing":
        (h.root / "etc/paper_weather_ensemble.toml").unlink()
    elif how == "checkpoint-missing":
        (h.root / "data/paper_weather_ensemble_state.json").unlink()
    elif how == "checkpoint-unreadable":
        (h.root / "data/paper_weather_ensemble_state.json").write_text("{not json")
    elif how == "no-basis":
        unit["ExecStart"] = unit["ExecStart"].replace("--domain weather", "--domain copy")
    elif how == "no-workdir":
        unit["WorkingDirectory"] = ""
    else:  # pragma: no cover
        raise AssertionError(how)


@pytest.mark.parametrize(
    ("how", "named"),
    [
        ("not-loaded", "unit is not loaded"),
        ("no-config", "passes no --config"),
        ("no-domain", "passes no --domain"),
        ("config-missing", "does not load"),
        ("checkpoint-missing", "which does not exist"),
        ("checkpoint-unreadable", "is unreadable"),
        ("no-basis", "no daily-loss day basis for domain 'copy'"),
        ("no-workdir", "no WorkingDirectory"),
    ],
)
def test_a_book_that_cannot_be_located_is_a_named_error_and_the_others_still_run(
    tmp_path, caplog, how, named
):
    h = ensemble_host(tmp_path)
    _break(h, how)
    # A second book that IS tripped still gets cleared in the same run.
    h.book(
        COMMODITY,
        domain="futures",
        config="c.toml",
        checkpoint="data/f.json",
        state=ensemble_checkpoint(current_day="2026-10-04@CME_TRADE_DATE"),
    )
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any(m.startswith(f"{ENSEMBLE}: ") and named in m for m in errors), errors
    assert h.read("data/f.json")["kill_switch"]["triggered"] is False


def test_control_every_book_located_and_nothing_wrong_exits_zero(tmp_path):
    """All ten units, each with a config; the ensemble tripped. Exit 0."""
    h = fill_rest(ensemble_host(tmp_path))
    assert h.main() == 0


# ── R3's cash identity, through check_r3's own grade ────────────────────────────────────


def _check_r3():
    spec = importlib.util.spec_from_file_location("check_r3", _REPO / "scripts/check_r3.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_r3"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_r3_still_passes_on_the_reset_checkpoint(tmp_path):
    """A ledger of 63 agreeing settles on 7 dates folds to its checkpoint: R3 PASSES.
    The checkpoint is saved tripped, the reset runs, and the reset checkpoint is graded
    again by check_r3's own `grade_book`: still PASS, with no `_BANKROLL_` row."""
    r3 = _check_r3()
    look = datetime(2026, 10, 6, 12, tzinfo=UTC)
    events: list[LedgerEvent] = []
    decided: dict[str, bool] = {}
    n = 0
    for d in range(7):
        for _ in range(9):
            n += 1
            at = look - timedelta(hours=2) - timedelta(days=d)
            target = at - timedelta(days=1)
            cid = f"KXHIGHNY-{target.strftime('%y%b%d').upper()}-B{60 + 2 * n}.5"
            common = {"domain": "weather_ensemble", "contract_id": cid}
            events.append(
                LedgerEvent(
                    **common,
                    event_type="fill",
                    side="yes",
                    quantity=1,
                    price_cents=40,
                    occurred_at=at - timedelta(hours=20),
                    idempotency_key=f"f{n}",
                )
            )
            events.append(
                LedgerEvent(
                    **common,
                    event_type="settlement",
                    side="",
                    quantity=0,
                    price_cents=100,
                    occurred_at=at,
                    idempotency_key=f"s{n}",
                    realized_pnl_cents=60,
                )
            )
            decided[cid] = True
    verdicts = VenueVerdicts(
        decided=decided,
        contradictory=frozenset(),
        unreadable=frozenset(),
        unfinalized={},
        fractional={},
        under_review=frozenset(),
    )

    def grade(tracker: PnLTracker):
        return r3.grade_book(
            "ens",
            ledger_domain="weather_ensemble",
            events=events,
            verdicts=verdicts,
            checkpoint=tracker,
            bankroll_cents=100_000,
            look=look,
        )

    tracker = fold_to_tracker(list(events), 100_000)
    assert grade(tracker).state is r3.State.PASS, grade(tracker).reasons
    h = Host(tmp_path)
    cp = "data/e.json"
    tracker.save_checkpoint(
        tmp_path / cp,
        kill_switch_state={**ENSEMBLE_KS, "current_day": "2026-10-04@KALSHI_ET"},
        drawdown_state=dict(ENSEMBLE_DD),
        tracked_orders=[],
    )
    h.book(ENSEMBLE, domain="weather", config="c.toml", checkpoint=cp)
    h.main(now=NOW)
    after = h.read(cp)
    assert after["kill_switch"]["triggered"] is False
    assert not [k for k in after.get("applied_adjustment_keys", []) if "_BANKROLL_" in k]
    reset = PnLTracker.from_checkpoint(tmp_path / cp)
    result = grade(reset)
    assert result.state is r3.State.PASS, result.reasons


# ── coverage: every calendar has a book, and the two missing books are in ──────────────


def _repo_unit_argv(unit: str) -> list[str]:
    """The repo unit file's ExecStart, continuation lines (`\\`) joined."""
    lines = (_REPO / "deploy/systemd-user" / unit).read_text().splitlines()
    i = next(i for i, ln in enumerate(lines) if ln.startswith("ExecStart="))
    parts = [lines[i].removeprefix("ExecStart=")]
    while parts[-1].rstrip().endswith("\\"):
        parts[-1] = parts[-1].rstrip()[:-1]
        i += 1
        parts.append(lines[i])
    return shlex.split(" ".join(parts))


def test_every_book_unit_is_a_repo_unit_that_names_its_config_and_domain():
    for unit in M.BOOK_UNITS:
        argv = _repo_unit_argv(unit)
        assert M._flag(argv, "--config"), unit
        assert M._flag(argv, "--domain"), unit


def test_every_basis_domain_has_a_book():
    """Both directions, from what the repo's units run: a calendar with no book is a
    halt nobody clears; a book with no calendar is an error every hour. A domain whose
    book is RETIRED is accounted for by its declaration, never by silence."""
    domains = {M._flag(_repo_unit_argv(u), "--domain") for u in M.BOOK_UNITS}
    retired = set(M.RETIRED_BOOK_DOMAINS)
    assert not domains & retired, f"a retired domain is still visited: {domains & retired}"
    assert domains | retired == set(_DOMAIN_BASIS), (
        f"unvisited={set(_DOMAIN_BASIS) - domains - retired}, "
        f"undeclared={domains - set(_DOMAIN_BASIS)}"
    )


def test_the_mlb_and_nhl_books_are_retired_with_a_dated_reason():
    for unit in ("sibyl-paper-mlb.service", "sibyl-paper-nhl.service"):
        assert unit not in M.BOOK_UNITS
    for domain in ("mlb", "nhl"):
        assert "2026-11-28" in M.RETIRED_BOOK_DOMAINS[domain]


def test_the_ensemble_and_the_commodity_book_are_visited():
    assert ENSEMBLE in M.BOOK_UNITS
    assert COMMODITY in M.BOOK_UNITS


def test_main_hands_each_book_the_day_on_its_own_calendar(tmp_path, monkeypatch):
    """At 20:30 EDT on 2026-09-08, the UTC date is the 9th. A book on KALSHI_ET is still
    on the 8th; CME and the venue's UTC are on the 9th. Every expectation is a literal."""
    h = Host(tmp_path)
    for unit in M.BOOK_UNITS:
        h.book(
            unit,
            domain=M._flag(_repo_unit_argv(unit), "--domain"),
            config=f"etc/{unit}.toml",
            checkpoint=None,
        )
    seen: dict[str, str] = {}

    def capture(book, basis_day):
        seen[book.unit] = basis_day
        return M.Decision(book, False, "captured"), None

    monkeypatch.setattr(M, "decide", capture)
    assert h.main(now=datetime(2026, 9, 9, 0, 30, tzinfo=UTC)) == 0
    assert seen == {
        "sibyl-paper-crypto.service": "2026-09-09@VENUE_UTC",
        "sibyl-paper-economics.service": "2026-09-08@KALSHI_ET",
        "sibyl-paper-nfl.service": "2026-09-08@KALSHI_ET",
        "sibyl-paper-weather.service": "2026-09-08@KALSHI_ET",
        "sibyl-paper-weather-ensemble.service": "2026-09-08@KALSHI_ET",
        "sibyl-paper-equities.service": "2026-09-08@NYSE_SESSION",
        "sibyl-paper-futures.service": "2026-09-09@CME_TRADE_DATE",
        "sibyl-paper-futures-commodity.service": "2026-09-09@CME_TRADE_DATE",
    }
    # the expectation agrees with the calendar module, not just with itself
    assert seen[ENSEMBLE] == (
        f"{civil_day(datetime(2026, 9, 9, 0, 30, tzinfo=UTC), Basis.KALSHI_ET).isoformat()}"
        "@KALSHI_ET"
    )


# ── round 1: the safety gates (tau's adjudication, 2026-10-06) ──────────────────────────


def test_f1_a_unit_running_no_paper_is_refused_before_any_stop_or_write(tmp_path, caplog):
    """A paper unit pointed at `--no-paper` would have had its LIVE book reset (Claude D1).
    `sibyl run`'s own parser reads the mode: the last flag wins."""
    h = fill_rest(ensemble_host(tmp_path))
    h.units[ENSEMBLE]["ExecStart"] = h.units[ENSEMBLE]["ExecStart"].replace(
        "--yes", "--yes --no-paper"
    )
    before = (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes()
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert h.calls == []
    assert (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes() == before
    assert any(
        r.getMessage().startswith(f"{ENSEMBLE}: its ExecStart is not verified paper")
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_f1_the_last_mode_flag_wins_as_sibyl_run_reads_it(tmp_path):
    """CONTROL: `--no-paper ... --paper` is paper to `sibyl run`, so the book resets."""
    h = fill_rest(ensemble_host(tmp_path))
    h.units[ENSEMBLE]["ExecStart"] = h.units[ENSEMBLE]["ExecStart"].replace(
        "run --paper", "run --no-paper --paper"
    )
    assert h.main() == 0
    assert h.read("data/paper_weather_ensemble_state.json")["kill_switch"]["triggered"] is False


def test_f1_a_command_that_is_not_sibyl_run_is_refused(tmp_path, caplog):
    h = fill_rest(ensemble_host(tmp_path))
    h.units[ENSEMBLE]["ExecStart"] = h.units[ENSEMBLE]["ExecStart"].replace(
        "sibyl run --paper", "sibyl doctor --paper"
    )
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert h.calls == []
    assert any("not a `sibyl run` command line" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("stop_rc", "after_stop"),
    [(1, "active"), (0, "active"), (0, "deactivating"), (1, "inactive")],
    ids=["stop-failed", "stop-returned-but-running", "stop-still-deactivating", "stop-rc-but-down"],
)
def test_f2_a_stop_that_did_not_complete_blocks_the_write(tmp_path, caplog, stop_rc, after_stop):
    """The trader overwrote the reset 3 s later while the output said RESET (Claude D3,
    reproduced). Nothing is written unless the stop returned 0 AND the unit reads
    inactive or failed. A unit that DID go down is started again."""
    h = fill_rest(ensemble_host(tmp_path))
    h.stop_rc[ENSEMBLE], h.after_stop[ENSEMBLE] = stop_rc, after_stop
    before = (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes()
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes() == before
    assert any(
        f"{ENSEMBLE}: the stop did not complete (rc={stop_rc}, ActiveState={after_stop!r})"
        in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
    started = ["systemctl", "--user", "start", ENSEMBLE] in h.calls
    assert started is (after_stop == "inactive")
    # the in-flight record: cleared when the unit is up (never stopped, or started
    # again); kept while it is still going down, for the next run to recover
    record = json.loads(M.INFLIGHT_PATH.read_text()) if M.INFLIGHT_PATH.exists() else {}
    assert (ENSEMBLE in record) is (after_stop == "deactivating")


@pytest.mark.parametrize(
    ("start_rc", "after_start"), [(1, "failed"), (0, "failed"), (0, "activating"), (1, "active")]
)
def test_f3_a_failed_start_is_a_named_failure_never_started(
    tmp_path, caplog, capsys, start_rc, after_start
):
    h = fill_rest(ensemble_host(tmp_path))
    h.start_rc[ENSEMBLE], h.after_start[ENSEMBLE] = start_rc, after_start
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        m.startswith(f"{ENSEMBLE}: the start failed (rc={start_rc}, ActiveState={after_start!r})")
        and "the book is DOWN" in m
        and "the reset WAS written" in m
        for m in messages
    ), messages
    assert f"{ENSEMBLE}: RESET" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "reason",
    [
        "manual: flash_crash",
        "sweep-fill ledger mirror failed — client/tracker divergence",
        "supervisor emergency pause",
        "reconciliation_escalation",
        "velocity_losing_streak",
        "consecutive_errors",
        "ruin",
        "Drawdown",
        "drawdown: 17.67%",
        "something_new",
        "",
        None,
    ],
)
def test_f4_only_a_daily_paper_limit_is_recovered(tmp_path, capsys, reason):
    """Claude D5 confirmed the old reset cleared the ledger-divergence trip and the
    supervisor pause. Only drawdown and daily_loss are recovered; everything else is
    preserved and its reason printed. CONTROL: a drawdown book in the same run."""
    h = fill_rest(Host(tmp_path))
    h.book(
        ENSEMBLE,
        domain="weather",
        config="e.toml",
        checkpoint="data/e.json",
        state=ensemble_checkpoint(trigger_reason=reason),
    )
    h.book(
        COMMODITY,
        domain="futures",
        config="c.toml",
        checkpoint="data/c.json",
        state=ensemble_checkpoint(current_day="2026-10-04@CME_TRADE_DATE"),
    )
    before = (tmp_path / "data/e.json").read_bytes()
    assert h.main() == 0
    assert (tmp_path / "data/e.json").read_bytes() == before
    out = capsys.readouterr().out
    assert (
        f"{ENSEMBLE}: nothing to do — triggered for {reason or ''!r}, which is not a daily paper limit"
        in out
    )
    assert h.read("data/c.json")["kill_switch"]["triggered"] is False
    assert f"{COMMODITY}: RESET — trigger_reason 'drawdown'" in out


def test_f4_a_daily_loss_trip_is_recovered(tmp_path):
    h = fill_rest(Host(tmp_path))
    h.book(
        ENSEMBLE,
        domain="weather",
        config="e.toml",
        checkpoint="data/e.json",
        state=ensemble_checkpoint(trigger_reason="daily_loss"),
    )
    assert h.main() == 0
    assert h.read("data/e.json")["kill_switch"]["triggered"] is False


def test_f6_at_most_one_reset_per_run(tmp_path, capsys):
    """Two slow stops could hit the job's 180 s timeout and leave a book stopped
    (Claude D7). The second eligible book waits for the next hourly run."""
    h = fill_rest(ensemble_host(tmp_path))
    h.book(
        COMMODITY,
        domain="futures",
        config="c.toml",
        checkpoint="data/c.json",
        state=ensemble_checkpoint(current_day="2026-10-04@CME_TRADE_DATE"),
    )
    before = (tmp_path / "data/c.json").read_bytes()
    assert h.main() == 0
    out = capsys.readouterr().out
    assert h.read("data/paper_weather_ensemble_state.json")["kill_switch"]["triggered"] is False
    assert (tmp_path / "data/c.json").read_bytes() == before
    assert (
        f"{COMMODITY}: nothing to do — eligible (trigger_reason 'drawdown'), deferred to the next run"
        in out
    )
    assert [c for c in h.calls if c[3] == COMMODITY] == []
    # the next run takes it
    assert h.main() == 0
    assert h.read("data/c.json")["kill_switch"]["triggered"] is False


def test_f6_a_dry_run_defers_the_same_way(tmp_path, capsys):
    h = fill_rest(ensemble_host(tmp_path))
    h.book(
        COMMODITY,
        domain="futures",
        config="c.toml",
        checkpoint="data/c.json",
        state=ensemble_checkpoint(current_day="2026-10-04@CME_TRADE_DATE"),
    )
    h.main("--dry-run")
    out = capsys.readouterr().out
    assert f"{ENSEMBLE}: WOULD RESET (dry run)" in out
    assert (
        f"{COMMODITY}: nothing to do — eligible (trigger_reason 'drawdown'), deferred to the next run"
        in out
    )
    assert h.calls == []


def test_f7_a_failure_between_the_temp_write_and_the_rename_leaves_the_original(
    tmp_path, monkeypatch, caplog
):
    """The write is a temp file, then os.replace: a failure in between leaves the
    original byte-identical and no temp file behind. The unit still comes back up."""
    h = fill_rest(ensemble_host(tmp_path))
    cp = tmp_path / "data/paper_weather_ensemble_state.json"
    before = cp.read_bytes()

    real_replace = M.os.replace

    def boom(src, dst, *a, **k):
        if Path(dst) == cp:  # the checkpoint only: the in-flight record still writes
            raise OSError("injected: disk full")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(M.os, "replace", boom)
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert cp.read_bytes() == before
    assert not cp.with_suffix(".tmp").exists()
    assert any(
        "the reset failed, nothing written: injected: disk full" in r.getMessage()
        for r in caplog.records
    )
    assert h.calls[-1] == ["systemctl", "--user", "start", ENSEMBLE]


def test_the_journal_reports_the_true_pre_reset_state(tmp_path, caplog):
    """D9: the rebase's own log line says was_triggered=True, not the fresh switch's False."""
    h = fill_rest(ensemble_host(tmp_path))
    with caplog.at_level("INFO"):
        h.main()
    assert any(
        "Kill switch rebased for paper reset (was_triggered=True" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records if "rebased" in r.getMessage()]


# ── round 2 (tau's adjudication, 2026-10-07) ────────────────────────────────────────────


def two_eligible(tmp_path) -> Host:
    """The ensemble and the commodity book, both tripped and eligible; the ensemble first."""
    h = fill_rest(ensemble_host(tmp_path))
    h.book(
        COMMODITY,
        domain="futures",
        config="c.toml",
        checkpoint="data/c.json",
        state=ensemble_checkpoint(current_day="2026-10-04@CME_TRADE_DATE"),
    )
    return h


def _stops(h: Host) -> list[list[str]]:
    return [c for c in h.calls if c[2] == "stop"]


@pytest.mark.parametrize(
    "how", ["start-fails-after-the-write", "stop-fails", "write-fails", "ineligible-after-the-stop"]
)
def test_g1_the_budget_counts_attempts_so_one_stop_per_run(tmp_path, monkeypatch, capsys, how):
    """OpenAI reproduced two resets in one run after a failed start; 30 + 90 + 90 = 210 s
    is past the job's 180 s. The slot is taken BEFORE the stop, whatever happens next."""
    h = two_eligible(tmp_path)
    cp = tmp_path / "data/paper_weather_ensemble_state.json"
    if how == "start-fails-after-the-write":
        h.start_rc[ENSEMBLE], h.after_start[ENSEMBLE] = 1, "failed"
    elif how == "stop-fails":
        h.stop_rc[ENSEMBLE], h.after_stop[ENSEMBLE] = 1, "active"
    elif how == "write-fails":
        real = M.os.replace

        def boom(src, dst, *a, **k):
            if Path(dst) == cp:
                raise OSError("injected")
            return real(src, dst, *a, **k)

        monkeypatch.setattr(M.os, "replace", boom)
    else:
        final = ensemble_checkpoint(triggered=False, current_day=TODAY_ET)
        h.on_stop[ENSEMBLE] = lambda: cp.write_text(json.dumps(final, indent=2))
    h.main()
    assert _stops(h) == [["systemctl", "--user", "stop", ENSEMBLE]]
    assert h.read("data/c.json")["kill_switch"]["triggered"] is True
    assert f"{COMMODITY}: nothing to do — eligible (trigger_reason 'drawdown'), deferred" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize(
    ("malformed", "refusal"),
    [
        (("--paper", "--unknown-option", "--no-paper"), "No such option: --unknown-option"),
        (("--paper=false",), "Option '--paper' does not take a value."),
        (("--bogus", "--no-paper"), "No such option: --bogus"),
        (("--paper", "--exchange"), "Option '--exchange' requires an argument."),
    ],
    ids=["unknown-option-between", "a-value-on-a-flag", "bogus-then-no-paper", "missing-value"],
)
def test_g2_a_line_sibyl_run_would_refuse_is_refused(tmp_path, caplog, malformed, refusal):
    """Refused with `sibyl run`'s OWN words. typer vendors click, so its exceptions are
    not click's classes: an `except click.ClickException` caught none of them."""
    h = fill_rest(ensemble_host(tmp_path))
    argv = shlex.split(h.units[ENSEMBLE]["ExecStart"].split("argv[]=")[1].split(" ;")[0])
    bad = [*argv[:2], *malformed, *[a for a in argv[2:] if a != "--paper"]]
    if malformed[-1] == "--exchange":
        bad = [*argv[:2], *[a for a in argv[2:] if a != "--paper"], *malformed]
    h.units[ENSEMBLE]["ExecStart"] = (
        f"{{ path=/x ; argv[]={shlex.join(bad)} ; ignore_errors=no ; start_time=[n/a] }}"
    )
    before = (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes()
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert h.calls == []
    assert (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes() == before
    assert any(
        r.getMessage()
        == f"{ENSEMBLE}: its ExecStart is not verified paper: `sibyl run` refuses it: {refusal}"
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_g2_a_repeated_config_is_the_last_one(tmp_path):
    """As `sibyl run` reads it (D8 was first-wins)."""
    h = Host(tmp_path)
    h.book(ENSEMBLE, domain="weather", config="real.toml", checkpoint="data/e.json")
    (tmp_path / "first.toml").write_text('[trader]\ncheckpoint_path = "data/first.json"\n')
    h.units[ENSEMBLE]["ExecStart"] = h.units[ENSEMBLE]["ExecStart"].replace(
        "--config real.toml", "--config first.toml --config real.toml"
    )
    book = _located(h, ENSEMBLE)
    assert book.config == tmp_path / "real.toml"
    assert book.checkpoint == tmp_path / "data/e.json"


def test_g3_the_record_is_written_before_the_stop_and_cleared_after_a_good_start(tmp_path):
    h = fill_rest(ensemble_host(tmp_path))
    seen: list[dict] = []
    h.on_stop[ENSEMBLE] = lambda: seen.append(json.loads(M.INFLIGHT_PATH.read_text()))
    assert h.main() == 0
    assert list(seen[0]) == [ENSEMBLE]
    assert not M.INFLIGHT_PATH.exists()


def test_g3_a_job_killed_between_the_stop_and_the_start_is_recovered_next_run(tmp_path, caplog):
    """The kill is simulated by the record left behind and the unit down. The next run
    starts it, says so, clears the record, and resets nothing else that run."""
    h = fill_rest(ensemble_host(tmp_path))
    h.units[ENSEMBLE]["ActiveState"] = "inactive"
    M.INFLIGHT_PATH.write_text(json.dumps({ENSEMBLE: "2026-10-06T22:05:00+00:00"}))
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert h.calls == [["systemctl", "--user", "start", ENSEMBLE]]
    assert h.units[ENSEMBLE]["ActiveState"] == "active"
    assert not M.INFLIGHT_PATH.exists()
    assert any(
        r.getMessage().startswith(f"{ENSEMBLE}: was stopped by a reset at 2026-10-06T22:05:00")
        and "started it, now active" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
    # the halt itself waits for the next run (the start used this run's attempt)
    assert h.read("data/paper_weather_ensemble_state.json")["kill_switch"]["triggered"] is True
    assert h.main() == 0
    assert h.read("data/paper_weather_ensemble_state.json")["kill_switch"]["triggered"] is False


def test_g3_after_a_failed_start_every_run_exits_1_until_the_unit_is_active(
    tmp_path, caplog, capsys
):
    h = fill_rest(ensemble_host(tmp_path))
    h.start_rc[ENSEMBLE], h.after_start[ENSEMBLE] = 1, "failed"
    assert h.main() == 1  # the reset is written, the start fails: DOWN
    assert json.loads(M.INFLIGHT_PATH.read_text()).keys() == {ENSEMBLE}
    for _ in range(2):
        caplog.clear()
        with caplog.at_level("ERROR"):
            assert h.main() == 1
        assert any(
            r.getMessage().startswith(f"{ENSEMBLE}: was stopped by a reset at")
            and "is DOWN" in r.getMessage()
            for r in caplog.records
        ), [r.getMessage() for r in caplog.records]
        out = capsys.readouterr().out
        assert f"{ENSEMBLE}: nothing to do" not in out  # never "not triggered", exit 0
    h.start_rc.pop(ENSEMBLE)
    h.after_start.pop(ENSEMBLE)
    assert h.main() == 1  # this run starts it: still reported
    assert not M.INFLIGHT_PATH.exists()
    assert h.main() == 0


def test_g3_a_stopped_unit_with_no_record_is_left_to_whoever_stopped_it(tmp_path, capsys):
    """CONTROL: F5 holds for units WITHOUT a record."""
    h = fill_rest(ensemble_host(tmp_path, active_state="inactive"))
    assert h.main() == 0
    assert h.calls == []
    assert "not reset (whoever stopped it decides); trigger_reason 'drawdown'" in (
        capsys.readouterr().out
    )


def test_g3_a_record_for_a_unit_already_back_up_is_cleared(tmp_path):
    """The book is not tripped here, so no reset in this run clears the record instead."""
    h = fill_rest(Host(tmp_path))
    h.book(
        ENSEMBLE,
        domain="weather",
        config="e.toml",
        checkpoint="data/e.json",
        state=ensemble_checkpoint(triggered=False, current_day=TODAY_ET),
    )
    M.INFLIGHT_PATH.write_text(json.dumps({ENSEMBLE: "2026-10-06T22:05:00+00:00"}))
    assert h.main() == 0
    assert not M.INFLIGHT_PATH.exists()


def test_g3_a_dry_run_reports_a_book_left_down_and_starts_nothing(tmp_path, caplog):
    h = fill_rest(ensemble_host(tmp_path))
    h.units[ENSEMBLE]["ActiveState"] = "inactive"
    M.INFLIGHT_PATH.write_text(json.dumps({ENSEMBLE: "2026-10-06T22:05:00+00:00"}))
    with caplog.at_level("ERROR"):
        assert h.main("--dry-run") == 1
    assert h.calls == []
    assert M.INFLIGHT_PATH.exists()
    assert any(
        "is DOWN" in r.getMessage() and "a real run starts it" in r.getMessage()
        for r in caplog.records
    )


def test_g3_an_unreadable_record_means_no_reset_this_run(tmp_path, caplog, capsys):
    h = fill_rest(ensemble_host(tmp_path))
    M.INFLIGHT_PATH.write_text("{not json")
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert _stops(h) == []
    # reported as deferred by the run's own budget, not as a failed write of the record
    assert f"{ENSEMBLE}: nothing to do — eligible (trigger_reason 'drawdown'), deferred" in (
        capsys.readouterr().out
    )
    assert h.read("data/paper_weather_ensemble_state.json")["kill_switch"]["triggered"] is True


# ── round 3 (tau: the delta panel, 2026-10-07) ──────────────────────────────────────────


def test_r3_a_book_that_flips_between_the_two_reads_is_reported_as_it_stood(
    tmp_path, monkeypatch, capsys
):
    """OpenAI reproduced it: the first read said not eligible, the operational path read
    again, found it eligible, and stopped it. A negative first decision is now reported as
    it stood, never handed to the operational path. The flipped book is visited BEFORE the
    eligible ensemble, so handing it over would spend the run's slot on it: the ensemble,
    eligible all along, must be the one stopped."""
    h = fill_rest(ensemble_host(tmp_path))  # WEATHER is not triggered, ENSEMBLE is
    assert M.BOOK_UNITS.index(WEATHER) < M.BOOK_UNITS.index(ENSEMBLE)
    real = M.decide
    flipped = []

    def decide(book, basis_day):
        result = real(book, basis_day)
        if book.unit == WEATHER and not flipped:
            flipped.append(True)
            (tmp_path / "data/paper_state_weather_v2.json").write_text(
                json.dumps(ensemble_checkpoint())  # now tripped, and eligible
            )
        return result

    monkeypatch.setattr(M, "decide", decide)
    assert h.main() == 0
    assert flipped
    assert _stops(h) == [["systemctl", "--user", "stop", ENSEMBLE]]
    out = capsys.readouterr().out
    assert f"{WEATHER}: nothing to do — not triggered" in out
    assert f"{ENSEMBLE}: RESET" in out


def test_r3_a_second_run_that_cannot_take_the_lock_touches_nothing(tmp_path, caplog, capsys):
    """The coordinated deploy runs this by hand right after the timer's :05 run: two runs
    must not interleave. The second says so and exits 0; --dry-run takes the lock too."""
    import fcntl

    h = fill_rest(ensemble_host(tmp_path))
    before = (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes()
    lock = M._lock_path()
    with lock.open("a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        for argv in ((), ("--dry-run",)):
            caplog.clear()
            with caplog.at_level("WARNING"):
                assert h.main(*argv) == 0
            assert any(
                r.getMessage().startswith("another reset run holds the lock")
                for r in caplog.records
            ), [r.getMessage() for r in caplog.records]
            assert capsys.readouterr().out == ""
    assert h.calls == []
    assert (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes() == before
    # released: the next run takes it and resets
    assert h.main() == 0
    assert h.read("data/paper_weather_ensemble_state.json")["kill_switch"]["triggered"] is False


def test_r3_a_record_that_cannot_be_written_stops_nothing(tmp_path, monkeypatch, caplog):
    """Kimi: the branch existed untested. Nothing is stopped, the error is named, exit 1."""
    h = fill_rest(ensemble_host(tmp_path))

    def refuse(_data):
        raise OSError("injected: read-only file system")

    monkeypatch.setattr(M, "_inflight_save", refuse)
    before = (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes()
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert h.calls == []
    assert (tmp_path / "data/paper_weather_ensemble_state.json").read_bytes() == before
    assert any(
        r.getMessage().startswith(
            f"{ENSEMBLE}: the in-flight record cannot be written, so nothing was stopped: "
            "injected: read-only file system"
        )
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_r3_one_records_recovery_error_does_not_skip_the_rest(tmp_path, caplog):
    """Kimi: each recorded unit is recovered on its own; an error is logged and counted."""
    h = fill_rest(ensemble_host(tmp_path))
    for unit in (ENSEMBLE, WEATHER):
        h.units[unit]["ActiveState"] = "inactive"
    M.INFLIGHT_PATH.write_text(
        json.dumps({ENSEMBLE: "2026-10-07T13:05:00+00:00", WEATHER: "2026-10-07T13:05:00+00:00"})
    )
    h.start_raises.add(ENSEMBLE)  # sorted first, so it would have skipped WEATHER
    with caplog.at_level("ERROR"):
        assert h.main() == 1
    assert h.units[WEATHER]["ActiveState"] == "active"
    assert json.loads(M.INFLIGHT_PATH.read_text()).keys() == {ENSEMBLE}
    assert any(
        r.getMessage().startswith(f"{ENSEMBLE}: recovering it failed: injected: cannot start")
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_r3_the_record_and_its_directory_are_fsynced(tmp_path, monkeypatch):
    """A host crash must not lose the record of a unit this job has stopped."""
    import stat

    synced: list[str] = []
    real = M.os.fsync

    def spy(fd):
        mode = M.os.fstat(fd).st_mode
        synced.append("dir" if stat.S_ISDIR(mode) else "file")
        return real(fd)

    monkeypatch.setattr(M.os, "fsync", spy)
    M._mark(ENSEMBLE)
    assert synced == ["file", "dir"]
    synced.clear()
    M._unmark(ENSEMBLE)  # the last entry: the file goes, and the directory is synced
    assert synced == ["dir"]
    assert not M.INFLIGHT_PATH.exists()
