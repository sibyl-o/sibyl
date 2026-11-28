"""The dashboard's books: ONE enumeration that every reader uses (B1, DB-04, #2520).

Before this module, each reader globbed its own filename pattern. On gmk's own data/
names, ``read_paper_states`` showed 18 rows: 15 live books, the retired crypto book and
two weather_v2 SIDECARS (``paper_state_*.json`` matched them), with the copy trader, v8c
and DX missing. The book table also gives 18 rows there: the COUNT is the same, the SET
differs by six, so only a set comparison catches it. The risk series took
``paper_*_state.json`` (so weather_v2 dropped out), and ``/metrics`` and ``llm_tools``
kept a per-domain map that still pointed weather at the retired
``paper_weather_fx_state.json``. Strategies, Settings and Risk each showed a different
set, NFL and the copy trader appeared nowhere, and dead crypto rows read ARMED.

The table below is built the way ``scripts/check_r3.py`` BOOKS is: one row per unit
that writes a book, with the state file its config names (``trader.checkpoint_path``,
the OCaml trader's ``general.checkpoint_path``, or the equities strategy's
``state_path``), plus a declared retired list. MEASURED on gmk at :data:`MEASURED`; the
configs under ``configs/`` and the units under ``deploy/`` are re-checked in CI, and
the ``/etc/sibyl`` rows are pinned to that measurement (a later drift reads as history,
not truth).

Never a book: a SIDECAR (``*.signal_registry.json``, ``*_settled_contracts.json``,
backups, locks, the equities residual stubs). Never a live book: a RETIRED one.

``halt_reader`` records what the book's trader reads to halt. The portal's halt button
writes ``data/kill_switches/<strategy>.halted`` (``strategy_kill_switch.halt_file``),
and no book's trader reads that file: its only acting readers are the festina, basis,
put-write and funding orchestrators, none of them a book here. So the button has no
effect on any book; the label says so until PO6. What each trader DOES read:

- ``data_quality_only``: the per-domain data-quality halt, through
  ``RiskManager.check_signal`` (``risk/data_quality_halt.py``): the LiveTrader books whose
  strategy emits signals, the Alpaca account's LiveTrader (``sibyl-equities-paper``) and
  the copy trader. That halt only LOGS unless the trader's MERGED config cascade
  (``load_config``: ``/etc/sibyl/config.toml``, the user config, ``./sibyl.toml``,
  ``--config``, ``SIBYL_CONFIG``) sets ``[risk] enforce_data_quality_halt = true``
  (:func:`dq_halt_mode`; "unknown" when a source cannot be read); none did when
  measured, and the copy trader's RiskManager never reads the flag;
- ``ipc_halt_json``: the IPC ``/tmp/sibyl-dx/halt.json`` (``ocaml/lib/trading/trader.ml``),
  which the ChatOps ``/halt`` consumer writes (``risk/halt_consumer.py``): DX;
- ``none``: no halt file at all: the econ market maker and VRP scripts (no RiskManager),
  and the six value-ledger books, whose strategy is headless (``equities_value.py``
  returns no signal, so nothing reaches ``check_signal``).

``latch`` records what the book persists of its kill switch (fold-2): its state file's
latch, ``none`` (the econ market maker and VRP: a constant block, never set), or
``unpersisted`` (the Alpaca account's LiveTrader keeps it in-process). The latch is
TRI-STATE on every page that shows a book's latch (:func:`book_latch`,
:func:`kill_switch_status`): Strategies, Settings, Paper Trading and ``llm_tools`` show
HALTED, ARMED, unknown, or "no kill switch", never ARMED for a latch the file does not
carry; Live shows only a HALT pill, for a latch that is set.

``tests/unit/monitoring/test_dashboard_books.py`` ties each value to the book's unit and
fails if a new reader of any of these files appears without a table edit.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: When and where the table's unit → config → state-file rows were measured.
MEASURED = "2026-10-09T19:19Z, gmk HEAD d89b15056"

PAPER = "paper"
#: A real broker connection holding simulated money. Two Alpaca PAPER accounts: the
#: equities snapshot's (Festina's account, /etc/sibyl/env; reconciled into the ledger as
#: broker-paper:equities-alpaca) and the DX trader's separate "sibyl-dx" account
#: (/etc/sibyl/alpaca-dx.env). Never counted with the simulated paper books: paper NAV
#: and the "N paper books" count exclude both.
BROKER_PAPER = "broker_paper"

#: Parsers, by the shape of the state file.
TRACKER = "paper_state"  # a PnLTracker-shaped checkpoint
LEDGER = "equities_ledger"  # an equities value ledger: NAV in nav_history
OCAML = "ocaml_checkpoint"  # the OCaml DX checkpoint

#: The book's trader reads no halt file at all.
HALT_READER_NONE = "none"
#: The book's trader reads only the per-domain DATA-QUALITY halt, through
#: ``RiskManager.check_signal`` (``risk/data_quality_halt.py``); nothing on the portal
#: writes that one, and it never reads the strategy halt file the button writes. Whether
#: that halt stops anything is per book: :func:`dq_halt_mode`.
HALT_READER_DQ = "data_quality_only"
#: :func:`dq_halt_mode` values.
DQ_ENFORCED = "enforced"
DQ_LOGGED_ONLY = "logged only"
#: The book's trader reads only the IPC halt.json (/tmp/sibyl-dx), which ChatOps
#: ``/halt`` writes; never the strategy halt file the portal's button writes.
HALT_READER_IPC = "ipc_halt_json"
HALT_NO_EFFECT = "halt: no effect (this book's trader does not read this halt file; PO6)"
HALT_WRITTEN_NO_EFFECT = (
    "halt file written, but this book's trader does not read it: no effect until PO6"
)
HALT_IPC_NO_EFFECT = (
    "halt: no effect (this book's trader reads only the IPC halt.json, which ChatOps"
    " /halt writes; PO6)"
)
HALT_WRITTEN_IPC_NO_EFFECT = (
    "halt file written, but this book's trader reads only the IPC halt.json, which"
    " ChatOps /halt writes: no effect until PO6"
)
_HALT_NOTES = {
    HALT_READER_NONE: (HALT_NO_EFFECT, HALT_WRITTEN_NO_EFFECT),
    HALT_READER_DQ: (HALT_NO_EFFECT, HALT_WRITTEN_NO_EFFECT),
    HALT_READER_IPC: (HALT_IPC_NO_EFFECT, HALT_WRITTEN_IPC_NO_EFFECT),
}
#: Shown when a portal halt file exists for a book: present, and inert.
PORTAL_FILE_NOTE = "portal halt file present (no effect)"
#: A running book whose unit's config sets no checkpoint: counted, no NAV.
NO_CHECKPOINT = "no checkpoint configured"
#: A declared book whose state file is absent.
NO_STATE_FILE = "state file missing"
#: A book whose state file exists but whose parse raised (R1 fold-3): its row says so,
#: with the error's CLASS only (the message can quote the file's data), and every other
#: book still reads.
STATE_UNREADABLE = "state unreadable"
#: A value ledger whose own kill-switch checkpoint (``kill_switch_file``) exists but
#: cannot be read as one (#2589): the row of :class:`LatchUnreadable`.
KS_CHECKPOINT_UNREADABLE = "kill-switch checkpoint unreadable"
#: A book that requires a checkpoint (:attr:`Book.requires_checkpoint`) and has none on
#: disk (#2583): the row of :class:`CheckpointMissing`.
CHECKPOINT_ABSENT = "checkpoint file absent"
#: A required book whose checkpoint exists and whose parser found no state in it (an
#: unpriced value ledger with no residual snapshot): never silence (#2583).
CHECKPOINT_NO_STATE = "checkpoint carries no state"
#: :func:`dd_limit`'s source when the book's config exists but cannot be parsed: the
#: book is UNASSESSED, never silently limitless.
CONFIG_UNREADABLE = "config unreadable"
#: A :func:`dd_limit` source that starts with this marks a book whose risk engine HAS a
#: drawdown limit the dashboard cannot read: unassessed, never "no limit".
UNASSESSED_PREFIX = "unassessed: "
#: The copy trader's checkpointed ``kill_switch_active`` is the executor's DAILY-LOSS
#: cutout (``copy_trade_executor``: set at ``max_daily_loss_cents``). It does NOT reset
#: at the UTC day roll: ``_filter_signal`` returns on the flag before
#: ``_check_kill_switch`` can reach its day-roll reset, and ``_load_pnl_state`` restores
#: it after a restart, so it stays until reset by hand (K1+K2 fold-2). It is not the
#: RiskManager latch, which copy_cli keeps in-process only. It stops the book trading,
#: so it counts as a halt, labelled as this cutout; never an envelope breach and never
#: a kill-switch latch on its own.
DAILY_LOSS_CUTOUT_LABEL = "halted: daily-loss cutout (stays until manually reset)"

#: The directory the gmk-only configs live in (``/etc/sibyl/*.toml``): the dashboard
#: reads each book's limits there; tests point it elsewhere.
ETC_SIBYL = Path("/etc/sibyl")
#: :func:`dq_halt_mode` when a config source the trader merges cannot be read here.
DQ_UNKNOWN = "unknown"
#: The basis every resolved DQ label states: only the checkout's committed unit is
#: read (installed host drop-ins and the user manager's environment are not).
DQ_BASIS = "per the committed unit"

#: What a book persists of its kill switch (fold-2 MUST 5). ``state``: its state file
#: carries the latch. ``none``: the book has no kill switch (the econ market maker and
#: VRP scripts write a constant ``kill_switch`` block they never set). ``unpersisted``:
#: its trader holds one in-process only (the Alpaca account's LiveTrader persists no
#: checkpoint; its snapshot writer's block is a constant), so the latch is unknown.
LATCH_STATE = "state"
LATCH_NONE = "none"
LATCH_UNPERSISTED = "unpersisted"
#: A book's kill-switch status as every page shows it (:func:`kill_switch_status`).
KS_HALTED = "HALTED"
KS_ARMED = "ARMED"
KS_UNKNOWN = "unknown"
KS_NONE = "no kill switch"

#: How often a book's writer checkpoints, so staleness is judged per book (K2), never
#: by the oldest file on the page.
CONTINUOUS = "continuous"  # every cycle: stale after an hour
#: Once per NYSE session (the value ledgers' Mon..Fri 09:45 ET wake, the Alpaca
#: snapshot's Mon..Fri 16:30 ET timer): stale once a whole session day has passed with
#: no write, by the NYSE calendar (:func:`weekday_writer_stale`), so a
#: Monday holiday is not a missed write.
WEEKDAY_DAILY = "weekday_daily"
STALE_AFTER_S: dict[str, int] = {CONTINUOUS: 3_600}


def weekday_writer_stale(mtime: float, now_dt: datetime) -> bool:
    """A once-a-session writer (K2 fold, the NYSE calendar): stale once a whole NYSE
    session day has passed with no write, i.e. a trading day lies strictly between
    the last write's New York date and today's. A Monday holiday after a Friday
    write is therefore not stale on Tuesday, where a flat 74 h read it stale."""
    from sibyl.civil import Basis, civil_day
    from sibyl.trading.festina.nyse_calendar import is_trading_day

    day = civil_day(datetime.fromtimestamp(mtime, UTC), Basis.NYSE_SESSION) + timedelta(days=1)
    today = civil_day(now_dt, Basis.NYSE_SESSION)
    if (today - day).days > 10:  # any ten days hold a session
        return True
    while day < today:
        if is_trading_day(day):
            return True
        day += timedelta(days=1)
    return False


def writer_stopped(cadence: str, last_write_s: float, now_dt: datetime) -> bool:
    """Whether a writer of ``cadence`` has missed its cadence by ``now_dt``: the one
    rule behind the risk envelope's ``stale_books`` (K2) and the right edge of every
    windowed metric (R1 fold-1).

    One rule, two clocks: K2 passes the state FILE's mtime, the windows pass the
    history's LAST SAMPLE. They agree only while every write appends a sample (on gmk
    they did for 17 of 17 books with samples, mtime minus last sample 0 s, vrp 0.2 s;
    tau, 2026-10-14T15:43Z). Known splits:

    * ``scripts/paper_vrp.py``'s failed-cycle path saves the state with no new sample,
      so its mtime moves on while its last sample does not: K2 can read it fresh while
      its windows say the data ended.
    * ``paper-trading.html``'s hero has a third rule (``state_age_s`` over 900 s, or
      7200 s for an equities book while the market is closed), which reads the value
      ledgers stale while this rule reads them fresh.
    """
    if cadence == WEEKDAY_DAILY:
        return weekday_writer_stale(last_write_s, now_dt)
    return now_dt.timestamp() - last_write_s > STALE_AFTER_S[cadence]


@dataclass(frozen=True)
class Book:
    """One book: what writes it, where its state lives, and how to read it."""

    key: str
    domain: str
    label: str
    #: Relative to the project root. None: the unit's config sets no checkpoint.
    state_file: str | None
    #: The systemd unit that writes it (user scope unless the unit is system-scope).
    unit: str
    #: The unit's config, as its ExecStart names it (None: a script with a default path).
    config: str | None
    parser: str = TRACKER
    venue: str = PAPER
    #: A challenger shadow: its model status is never "production". It is still a
    #: running paper book, so it IS in the paper totals, shown as a challenger line.
    challenger: bool = False
    #: What the book's trader reads to halt. The default is what a LiveTrader book whose
    #: strategy emits signals reads; every other book declares its own.
    halt_reader: str = HALT_READER_DQ
    #: An equities ledger book's residual snapshot, read only when the ledger has no NAV.
    fallback_file: str | None = None
    retired: bool = False
    #: The units that place the book's orders, when they are not ``unit`` (the Alpaca
    #: account: ``unit`` writes the snapshot, these trade it).
    trader_units: tuple[str, ...] = ()
    #: The config of the process that reads the halt, when it is not ``config``.
    trader_config: str | None = None
    #: False when the book's RiskManager is built without the config's
    #: ``enforce_data_quality_halt`` (the copy trader's), so its DQ halt only logs.
    dq_flag_honoured: bool = True
    #: What the book persists of its kill switch (:data:`LATCH_STATE` /
    #: :data:`LATCH_NONE` / :data:`LATCH_UNPERSISTED`); read by :func:`book_latch`.
    latch: str = LATCH_STATE
    #: The book's KillSwitch checkpoint when it is NOT the state file: a value ledger's
    #: LiveTrader checkpoints its kill switch to the config's ``trader.checkpoint_path``.
    kill_switch_file: str | None = None
    #: How often the writer checkpoints (:data:`CONTINUOUS` / :data:`WEEKDAY_DAILY`).
    cadence: str = CONTINUOUS
    #: The book's trading runs a risk engine that holds its config's ``[risk]`` limits
    #: (a LiveTrader, value ledgers included even though their strategy is headless; the
    #: copy trader; the OCaml engine). False for the market maker and VRP scripts.
    risk_engine: bool = True
    #: Set when the risk engine takes its limits from somewhere other than the book's
    #: config (the copy trader's RiskManager reads the ``load_config(None)`` cascade,
    #: copy_cli.py): the dashboard cannot resolve that limit, so the book is
    #: UNASSESSED with this reason, never judged against a file the engine ignores.
    limits_elsewhere: str | None = None

    @property
    def strategy(self) -> str:
        """The book's key in /api/strategies, halt files and the Settings table."""
        return f"paper_{self.key}"

    @property
    def halt_note(self) -> str | None:
        """The label beside the book's halt button: what pressing it does."""
        notes = _HALT_NOTES.get(self.halt_reader)
        return notes[0] if notes else None

    @property
    def halt_result(self) -> str | None:
        """What the halt route answers after writing the book's halt file."""
        notes = _HALT_NOTES.get(self.halt_reader)
        return notes[1] if notes else None

    def path(self, project_root: Path) -> Path | None:
        return None if self.state_file is None else project_root / self.state_file

    def config_path(self, project_root: Path, config: str | None = None) -> Path | None:
        """A config on this host: ``/etc/sibyl/...`` under :data:`ETC_SIBYL`, anything
        else under the project root (default: the book's own ``config``)."""
        rel = self.config if config is None else config
        if rel is None:
            return None
        if rel.startswith("/etc/sibyl/"):
            return ETC_SIBYL / rel.removeprefix("/etc/sibyl/")
        return project_root / rel

    def kill_switch_path(self, project_root: Path) -> Path | None:
        """Where the book's own kill switch is checkpointed."""
        rel = self.kill_switch_file or self.state_file
        return None if rel is None else project_root / rel

    @property
    def requires_checkpoint(self) -> bool:
        """Whether the book must have its checkpoint on disk (#2583): it names a
        ``state_file`` and its writer runs (it is not retired). ``nfl``'s config sets no
        checkpoint, so it requires none. A book that requires one and has none is a named,
        unread row in every halt reader (:func:`missing_checkpoint`), never silence."""
        return self.state_file is not None and not self.retired


def _ledger(horizon: str, unit: str, config: str, ledger: str, *, kill_switch: str | None) -> Book:
    return Book(
        key=f"equities_{horizon}",
        domain="equities",
        label=f"Equities {horizon}",
        state_file=f"data/{ledger}",
        unit=unit,
        config=config,
        parser=LEDGER,
        fallback_file=f"data/paper_equities_{horizon}_state.json",
        # Headless: equities_value.py's strategy returns no signal (its trading
        # happens in the internal ledger), so nothing reaches check_signal.
        halt_reader=HALT_READER_NONE,
        kill_switch_file=kill_switch,
        cadence=WEEKDAY_DAILY,
    )


#: The 18 live books, in display order (20 until mlb and nhl retired, 2026-11-28).
BOOKS: tuple[Book, ...] = (
    Book("economics", "economics", "Economics", "data/paper_economics_state.json",
         "sibyl-paper-economics", "configs/paper_economics.toml"),
    # scripts/paper_mm_kalshi.py's default path; its MarketMaker uses no RiskManager.
    Book("mm_economics", "economics", "Econ MM", "data/paper_mm_economics_state.json",
         "sibyl-paper-econ-mm", None, halt_reader=HALT_READER_NONE, latch=LATCH_NONE,
         risk_engine=False),
    Book("futures", "futures", "Futures", "data/paper_futures_state.json",
         "sibyl-paper-futures", "configs/paper_futures.toml"),
    Book("futures_commodity", "futures", "Futures (Commodity/FX)",
         "data/paper_futures_commodity_state.json", "sibyl-paper-futures-commodity",
         "configs/paper_futures_commodity.toml"),
    # A RUNNING book whose config sets checkpoint_path '': its kill switch and P&L are
    # not persisted (a finding of its own; the config is not changed here).
    Book("nfl", "nfl", "NFL", None, "sibyl-paper-nfl", "/etc/sibyl/paper_nfl.toml"),
    Book("weather_v2", "weather", "Weather v2", "data/paper_state_weather_v2.json",
         "sibyl-paper-weather", "/etc/sibyl/paper_weather.toml"),
    Book("weather_ensemble", "weather", "Weather (Ensemble)",
         "data/paper_weather_ensemble_state.json", "sibyl-paper-weather-ensemble",
         "/etc/sibyl/paper_weather_ensemble.toml"),
    # scripts/paper_vrp.py: no RiskManager.
    Book("vrp", "vrp", "VRP Harvest", "data/paper_vrp_state.json",
         "sibyl-paper-vrp", "/etc/sibyl/paper_vrp.toml", halt_reader=HALT_READER_NONE,
         latch=LATCH_NONE, risk_engine=False),
    # The config sets no checkpoint_path; copy_cli writes the state itself (copy_cli.py,
    # /opt/sibyl/shared/state, which is the data/ directory on gmk).
    Book("copy_trader", "copy", "Copy trader", "data/paper_copy_trader_state.json",
         "sibyl-paper-copy-trader", "/etc/sibyl/paper_copy_trader.toml",
         dq_flag_honoured=False,  # copy_cli builds RiskManagerConfig without the flag
         # Its RiskManager latch is in-process only (copy_cli); the checkpointed
         # kill_switch_active is the executor's daily-loss cutout (daily_loss_cutout).
         latch=LATCH_UNPERSISTED,
         limits_elsewhere=(
             "its RiskManager reads the load_config cascade (/etc/sibyl/config.toml,"
             " user, project, SIBYL_CONFIG), not this book's --config"
         )),
    # The Alpaca paper account's snapshot (scripts/paper_equities.py, via the equities
    # rebalance/snapshot units): broker-paper, never a simulated paper book.
    # Its orders are placed by sibyl-equities-paper (a LiveTrader: the data-quality
    # halt) and the monthly sibyl-equities-rebalance script (no halt read); its config
    # persists no checkpoint, so the book's state is the snapshot's.
    Book("equities", "equities", "Equities (Alpaca paper account)",
         "data/paper_equities_state.json", "sibyl-equities-snapshot", None,
         venue=BROKER_PAPER,
         trader_units=("sibyl-equities-paper", "sibyl-equities-rebalance"),
         trader_config="/etc/sibyl/paper-equities-alpaca.toml",
         # The snapshot's kill_switch block is a constant; the LiveTrader's own latch
         # is never checkpointed (its config sets no checkpoint_path).
         latch=LATCH_UNPERSISTED,
         cadence=WEEKDAY_DAILY),
    # Each ledger's LiveTrader checkpoints its kill switch to the config's
    # trader.checkpoint_path (pinned against the configs in CI).
    _ledger("30d", "sibyl-paper-equities-30d", "configs/paper_equities_30d.toml",
            "equities_value_30d_ledger.json",
            kill_switch="data/equities_value_30d_checkpoint.json"),
    _ledger("60d", "sibyl-paper-equities-60d", "configs/paper_equities_60d.toml",
            "equities_value_60d_ledger.json",
            kill_switch="data/equities_value_60d_checkpoint.json"),
    _ledger("90d", "sibyl-paper-equities-90d", "configs/paper_equities_90d.toml",
            "equities_value_90d_ledger.json",
            kill_switch="data/equities_value_90d_checkpoint.json"),
    _ledger("120d", "sibyl-paper-equities-120d", "configs/paper_equities_120d.toml",
            "equities_value_120d_ledger.json",
            kill_switch="data/equities_value_120d_checkpoint.json"),
    _ledger("250d", "sibyl-paper-equities-250d", "configs/paper_equities_250d.toml",
            "equities_value_250d_ledger.json",
            kill_switch="data/equities_value_250d_checkpoint.json"),
    # The primary book's ledger carries no horizon token; its strategy holds 252d. Its
    # config sets no trader.checkpoint_path, so its kill switch is not persisted.
    _ledger("252d", "sibyl-paper-equities", "configs/paper_equities.toml",
            "equities_value_ledger.json", kill_switch=None),
    # v7 is production; v8c is a challenger shadow and never reads as production.
    Book("equities_v8c", "equities", "Equities v8c (challenger)",
         "data/equities_v8c/paper_state.json", "sibyl-equities-v8c-paper",
         "/etc/sibyl/paper_equities_v8c.toml", challenger=True),
    # The OCaml paper-alpaca trader: broker-paper (its checkpoint equity was $97,814.74
    # on gmk at 2026-10-09T21:18:48Z; as a paper book it would have entered paper NAV).
    # Its account is NOT the snapshot's: sibyl-dx-paper loads /etc/sibyl/alpaca-dx.env
    # LAST (drop-in alpaca-dx.conf: the Alpaca paper account "sibyl-dx", isolated from
    # Festina's book by #1545), while the snapshot and positions-reconcile units load
    # only /etc/sibyl/env (credential NAMES read on gmk 2026-10-09T21:52:27Z). So Risk
    # counts its positions once, as a book of its own. Its config writes
    # data/dx_paper_alpaca_checkpoint.json; the dashboard read
    # ocaml/data/dx_edge_harvest_checkpoint.json, which does not exist on gmk, so DX
    # never appeared. The per-sleeve dx_paper_*_checkpoint.json files belong to the DX
    # page (no per-sleeve unit was running at 2026-10-09T19:34Z). It polls the IPC
    # /tmp/sibyl-dx/halt.json each cycle (trader.ml), the ChatOps /halt path; never the
    # portal's strategy halt file.
    Book("dx", "dx", "DX (paper-alpaca)", "data/dx_paper_alpaca_checkpoint.json",
         "sibyl-dx-paper", "configs/paper_alpaca_delta_hedge.toml", parser=OCAML,
         venue=BROKER_PAPER, halt_reader=HALT_READER_IPC),
)  # fmt: skip

#: Books whose writer no longer runs. Never counted, never ARMED. Measured on gmk
#: 2026-10-09T20:00:03Z: sibyl-paper-crypto and sibyl-paper-weather-fx are loaded,
#: disabled and inactive in both scopes (their unit files remain under deploy/);
#: sibyl-paper-harvester is not found in either scope. mlb and nhl: RETIRED by operator
#: decision 2026-11-28 with their retrains (scripts/paper_daemon_watchdog.py
#: RETIRED_UNITS); their unit files remain under deploy/, and on gmk the operator stops
#: and disables them (user scope) after this change merges.
RETIRED_BOOKS: tuple[Book, ...] = (
    Book("crypto", "crypto", "Crypto", "data/paper_crypto_state.json",
         "sibyl-paper-crypto", None, retired=True),
    Book("harvester", "harvester", "Harvester", "data/paper_harvester_state.json",
         "sibyl-paper-harvester", None, retired=True),
    Book("weather_fx", "weather", "Weather FX", "data/paper_weather_fx_state.json",
         "sibyl-paper-weather-fx", None, retired=True),
    Book("mlb", "mlb", "MLB", "data/paper_mlb_state.json",
         "sibyl-paper-mlb", None, retired=True),
    Book("nhl", "nhl", "NHL", "data/paper_nhl_state.json",
         "sibyl-paper-nhl", None, retired=True),
)  # fmt: skip

#: Strategy-attribution rows (the recommendations queue) of the retired crypto book's
#: strategies. Their last filled rows (gmk data/recommendations/recommendations.jsonl,
#: read 2026-10-09T21:14:38Z): crypto_aggressive 2026-08-04, crypto_baseline 2026-08-03,
#: crypto_conservative 2026-08-02.
RETIRED_ATTRIBUTION: frozenset[str] = frozenset(
    {"crypto_aggressive", "crypto_conservative", "crypto_baseline"}
)


#: Deploy units that run a book writer (``sibyl run``, ``sibyl copy run``, an OCaml
#: ``paper-*`` engine, a ``scripts/paper_*.py``) but are not a book row, with the reason
#: (measured on gmk 2026-10-09T22:45:14Z). The converse tripwire in the tests fails on a
#: new such unit that is neither a book's unit nor listed here.
NOT_BOOK_UNITS: dict[str, str] = {
    "sibyl-equities-paper": (
        "places the Alpaca account's orders (book `equities`, the snapshot); "
        "persists no checkpoint"
    ),
    "sibyl-equities-rebalance": "the monthly Alpaca rebalance; book `equities`",
    "sibyl-tournament@": (
        "tournament variants (data/tournament/<v>/), shown on the tournament "
        "leaderboard; @equities_baseline and @equities_v8c_shadow running"
    ),
    "sibyl-copy-trader": (
        "the system-scope twin of sibyl-paper-copy-trader: inactive, disabled"
    ),
    "sibyl-dx-paper-covered-call": "a per-sleeve OCaml engine: inactive, disabled",
    "sibyl-strat@": "the per-sleeve OCaml engines (paper_alpaca_<sleeve>.toml): no instance loaded",
    "sibyl-paper-crypto-v7": "retired crypto variant: inactive, disabled",
    "sibyl-paper-crypto-v9": "retired crypto variant: inactive, disabled",
    "sibyl-paper-crypto-dx": "retired crypto variant: inactive, disabled",
    "sibyl-paper-kraken": "inactive, disabled",
    "sibyl-paper-ibkr-dx": "inactive, disabled",
    "sibyl-paper-kalshi-dx": "inactive, disabled",
    "sibyl-trader": "the LIVE trader template (/etc/sibyl/config.toml): inactive, static",
    "sibyl-trader-debian": "the LIVE trader template: inactive, static",
    "sibyl-paper-killswitch-reset": "tooling: re-arms kill switches, writes no book",
    "sibyl-paper-ledger-soak": "tooling: the ledger soak check, writes no book",
    "sibyl-paper-watchdog": "tooling: the paper-daemon watchdog, writes no book",
}  # fmt: skip


def _unit_scopes(unit: str, project_root: Path) -> list[tuple[str, list[Path]]]:
    """The unit's committed files per scope (``deploy/systemd-user``, ``deploy/systemd``),
    each its main file then its drop-ins in systemd order."""
    out: list[tuple[str, list[Path]]] = []
    for scope in ("deploy/systemd-user", "deploy/systemd"):
        main = project_root / scope / f"{unit}.service"
        if main.is_file():
            drop_ins = sorted((project_root / scope / f"{unit}.service.d").glob("*.conf"))
            out.append((scope, [main, *drop_ins]))
    return out


#: The unit directives :func:`_trader_config_sources` reads; the last two are refused.
_UNIT_KEYS = (
    "WorkingDirectory", "Environment", "EnvironmentFile", "User",
    "UnsetEnvironment", "PassEnvironment",
)  # fmt: skip
#: An env-file line the dashboard trusts: ``KEY=VALUE`` with a plain key and a value
#: holding no whitespace, quote, backslash, ``$`` or backtick (B1 fold-4: an ALLOW-list;
#: systemd's grammar has escapes, continuations and quoting this parser does not chase).
_PLAIN_ENV_LINE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=[^\s\"'\\$`]*")
#: An ``Environment=`` token it trusts: the same plain assignment, bare or wholly
#: double-quoted (systemd unquotes ``"PATH=/a:/b"``), and no ``%`` specifier.
_PLAIN_ENV_TOKEN = re.compile(r"(\"?)([A-Za-z_][A-Za-z0-9_]*=[^\s\"'\\$`%]*)\1")
#: An ``EnvironmentFile=`` it trusts: one absolute path, ``-`` allowed, no glob,
#: specifier, quote or escape.
_PLAIN_ENV_FILE = re.compile(r"-?/[^\s*?\[\]%$`\\\"']+")
ENV_SYNTAX = "env file uses syntax the dashboard does not parse"
UNIT_SYNTAX = "unit uses syntax the dashboard does not parse"


def _directives(paths: list[Path]) -> dict[str, list[str]]:
    """The :data:`_UNIT_KEYS` directives' values, read from LOGICAL lines (a trailing
    backslash joins the next line, as systemd does, so an ``ExecStart`` argument line is
    never mistaken for a directive). ``"\\"`` is set when one of these directives is
    itself continued over lines: refused, never parsed."""
    out: dict[str, list[str]] = {}
    for path in paths:
        pending, continued = "", False
        for raw in path.read_text(encoding="utf-8").splitlines():
            if raw.rstrip().endswith("\\"):
                pending += raw.rstrip()[:-1] + " "
                continued = True
                continue
            line, pending = pending + raw, ""
            key, sep, value = line.strip().partition("=")
            key = key.strip()  # systemd accepts `Environment =X=…` (verified on 257)
            if sep and key in _UNIT_KEYS:
                out.setdefault(key, []).append(value.strip())
                if continued:
                    out.setdefault("\\", []).append(key)
            continued = False
        if continued:
            # systemd parses a continuation still open at EOF; refused, never dropped.
            out.setdefault("\\", []).append("<eof>")
    return out


def _env_file_sibyl_config(lines: list[str]) -> tuple[bool, str | None]:
    """(trusted, value) of ``SIBYL_CONFIG`` in an env file. The whole file is read and
    scanned; it is trusted ONLY if every line is blank, a ``#``/``;`` comment, or a
    :data:`_PLAIN_ENV_LINE`; only ``SIBYL_CONFIG`` is kept, the later line winning. No
    value is ever echoed."""
    value: str | None = None
    for raw in lines:
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if not _PLAIN_ENV_LINE.fullmatch(line):
            return False, None
        key, _, val = line.partition("=")
        if key == "SIBYL_CONFIG":
            value = val
    return True, value


def _sibyl_config_from_unit(d: dict[str, list[str]]) -> tuple[str | None, str | None]:
    """(reason it cannot be resolved, value) of ``SIBYL_CONFIG`` as the unit's process
    sees it. Trusted ONLY for plain ``Environment=`` tokens, at most one absolute
    ``EnvironmentFile=``, and no ``UnsetEnvironment=``/``PassEnvironment=`` or
    continuation (:data:`UNIT_SYNTAX` otherwise). systemd reads ``EnvironmentFile=``
    after ``Environment=`` and lets the file override it (systemd.exec(5);
    exec-invoke.c merges ``files_env`` last)."""
    if "\\" in d or "UnsetEnvironment" in d or "PassEnvironment" in d:
        return UNIT_SYNTAX, None
    value: str | None = None
    for assignment in d.get("Environment", []):
        tokens = assignment.split()
        if not tokens:
            return UNIT_SYNTAX, None  # `Environment=` alone resets the list
        for token in tokens:
            m = _PLAIN_ENV_TOKEN.fullmatch(token)
            if m is None:
                return UNIT_SYNTAX, None
            name, _, val = m.group(2).partition("=")
            if name == "SIBYL_CONFIG":
                value = val
    files = d.get("EnvironmentFile", [])
    if len(files) > 1 or any(not _PLAIN_ENV_FILE.fullmatch(f) for f in files):
        return UNIT_SYNTAX, None
    for entry in files:
        optional = entry.startswith("-")
        name = entry.lstrip("-")
        path = (
            ETC_SIBYL / name.removeprefix("/etc/sibyl/")
            if name.startswith("/etc/sibyl/")
            else Path(name)
        )
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            if optional:
                continue
            return "a required env file is missing", None
        except (OSError, UnicodeDecodeError):
            return "an env file is unreadable", None
        trusted, file_value = _env_file_sibyl_config(lines)
        if not trusted:
            return ENV_SYNTAX, None
        if file_value is not None:
            value = file_value
    return None, value


def _checkout_dir(project_root: Path) -> str:
    """The ``WorkingDirectory`` a trader's unit must name for the trader to run in the
    checkout this dashboard reads (``project_root``, B1 fold-6): its ``./sibyl.toml``
    and relative paths are then this checkout's files. On gmk that is the deploy
    checkout every trader unit names; on any other host no unit names it, so no label
    resolves there. Tests over the committed units point this seam at their tmp root."""
    return str(project_root)


def _on_checkout(path: str, project_root: Path) -> Path:
    """A path the trader names, on this host: ``/etc/sibyl/...`` under
    :data:`ETC_SIBYL`, another absolute path as itself, a relative one under the
    trader's WorkingDirectory, which :func:`_trader_config_sources` has checked is this
    checkout (``project_root``)."""
    if path.startswith("/etc/sibyl/"):
        return ETC_SIBYL / path.removeprefix("/etc/sibyl/")
    return Path(path) if Path(path).is_absolute() else project_root / path


def _trader_config_sources(book: Book, project_root: Path) -> tuple[list[Path] | None, str]:
    """The config files the book's trader merges, in ``load_config`` order
    (``loader.py``): ``/etc/sibyl/config.toml``, the user config, ``./sibyl.toml`` in
    its WorkingDirectory, its ``--config``, ``SIBYL_CONFIG``; or None with the reason
    one of them cannot be resolved from the checkout's committed unit: the unit is not
    in ``deploy/``, its scopes disagree, it runs outside this checkout or as
    another user, or its environment holds a construct this parser does not model.
    Installed drop-ins and the user manager's environment are NOT read (the basis is
    the committed unit, :data:`DQ_BASIS`; reading ``systemctl show`` is a follow-up).
    """
    from sibyl.config import loader

    unit = book.trader_units[0] if book.trader_units else book.unit
    scopes = _unit_scopes(unit, project_root)
    if not scopes:
        return None, "its unit is not in deploy/"
    seen: set[tuple[tuple[str, ...], str | None]] = set()
    for scope, files in scopes:
        d = _directives(files)
        # A user-scope unit runs as its manager's user; a system one as User=. Both
        # must be sibyl, the dashboard's own user, so the user config is the same file.
        users = d.get("User", [])
        run_as = users[-1] if users else (None if scope.endswith("-user") else "root")
        if run_as not in (None, "sibyl"):
            return None, "it runs as another user"
        reason, value = _sibyl_config_from_unit(d)
        if reason is not None:
            return None, reason
        seen.add((tuple(d.get("WorkingDirectory", [])[-1:]), value))
    if len(seen) != 1:
        return None, "its unit's scopes would merge different sources"
    ((cwd, sibyl_config),) = seen
    if cwd != (_checkout_dir(project_root),):
        return None, "it runs outside the checkout this dashboard reads"
    system = ETC_SIBYL / loader._SYSTEM_CONFIG.name
    sources = [system, loader._USER_CONFIG, project_root / loader._PROJECT_CONFIG.name]
    explicit = book.trader_config or book.config
    if explicit is not None:
        sources.append(_on_checkout(explicit, project_root))
    if sibyl_config:
        sources.append(_on_checkout(sibyl_config, project_root))
    return sources, DQ_BASIS


def dq_halt_detail(book: Book, project_root: Path) -> tuple[str | None, str | None]:
    """(mode, note): whether the book's data-quality halt STOPS a signal
    (:data:`DQ_ENFORCED`) or only logs one (:data:`DQ_LOGGED_ONLY`), or
    :data:`DQ_UNKNOWN`, with the label's basis or the reason it is unknown; (None,
    None) for a book that reads no DQ halt.

    The flag is resolved the way the trader builds it: ``sibyl run --config X`` takes
    ``RiskConfig`` from ``load_config``'s MERGED cascade, so a ``[risk]
    enforce_data_quality_halt`` in any source counts, the last one that sets it
    winning; unset, it defaults to False. A missing explicit ``--config`` (load_config
    raises), a source this process cannot read, or a unit whose sources it cannot
    resolve is unknown, never a default "logged only". The copy trader's RiskManager
    never reads the flag.
    """
    if book.halt_reader != HALT_READER_DQ:
        return None, None
    if not book.dq_flag_honoured:
        return DQ_LOGGED_ONLY, "its RiskManager is built without the flag"
    sources, note = _trader_config_sources(book, project_root)
    if sources is None:
        return DQ_UNKNOWN, note
    explicit = book.trader_config or book.config
    explicit_path = _on_checkout(explicit, project_root) if explicit is not None else None
    value: Any = False
    for path in sources:
        try:
            cfg = tomllib.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if path == explicit_path:
                return DQ_UNKNOWN, "config missing"  # load_config raises on it
            continue  # load_config skips a missing cascade source
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            return DQ_UNKNOWN, "a config source is unreadable"
        risk = cfg.get("risk")
        if isinstance(risk, dict) and "enforce_data_quality_halt" in risk:
            value = risk["enforce_data_quality_halt"]
    if not isinstance(value, bool):
        return DQ_UNKNOWN, "the flag is not a bool"
    return (DQ_ENFORCED if value else DQ_LOGGED_ONLY), note


def dq_halt_mode(book: Book, project_root: Path) -> str | None:
    """The mode of :func:`dq_halt_detail`."""
    return dq_halt_detail(book, project_root)[0]


def kill_switch_triggered(raw: Any) -> bool | None:
    """Whether a checkpoint's own kill switch is LATCHED; None when it carries none.

    The shapes differ by writer: PnLTracker ``kill_switch.triggered``, the market
    maker's ``active``, the OCaml engine's ``kill_switch_state.killed``. The copy
    trader's top-level ``kill_switch_active`` is NOT a latch: it is the executor's
    daily-loss cutout (:func:`daily_loss_cutout`), and its RiskManager latch is never
    checkpointed, so the copy trader's latch reads None (unknown).
    """
    if not isinstance(raw, dict):
        return None
    flags: list[Any] = []
    for key in ("kill_switch", "kill_switch_state"):
        ks = raw.get(key)
        if isinstance(ks, dict):
            flags.extend(ks[k] for k in ("triggered", "active", "killed") if k in ks)
    if not flags:
        return None
    return any(bool(f) for f in flags)


def book_latch(book: Book, raw: Any) -> bool | None:
    """The book's own kill-switch latch, TRI-STATE (fold-2 MUST 5): True latched, False
    armed, None unknown. A book that persists no latch (:data:`LATCH_NONE`,
    :data:`LATCH_UNPERSISTED`) is None whatever its file's constant block says."""
    if book.latch != LATCH_STATE:
        return None
    return kill_switch_triggered(raw)


def kill_switch_status(book: Book, latch: bool | None, cutout: bool | None = None) -> str:
    """The status every page shows: :data:`KS_HALTED`, :data:`KS_ARMED`,
    :data:`KS_UNKNOWN` (a latch the file does not carry), :data:`KS_NONE`, or, while
    the copy trader's daily-loss cutout holds, :data:`DAILY_LOSS_CUTOUT_LABEL` (a halt
    that is never its kill switch). Never ARMED for an unknown latch or a book with no
    kill switch."""
    if latch is True:
        return KS_HALTED
    if cutout:
        return DAILY_LOSS_CUTOUT_LABEL
    if book.latch == LATCH_NONE:
        return KS_NONE
    if latch is None:
        return KS_UNKNOWN
    return KS_ARMED


def daily_loss_cutout(raw: Any) -> bool | None:
    """The copy trader's daily-loss cutout (its top-level ``kill_switch_active``, which
    only the copy writers persist); None when the state carries none. It halts the
    book until it is reset by hand (:data:`DAILY_LOSS_CUTOUT_LABEL`)."""
    if not isinstance(raw, dict) or "kill_switch_active" not in raw:
        return None
    return bool(raw["kill_switch_active"])


def kill_switch_basis(raw: Any) -> tuple[int, int] | None:
    """The kill switch's own drawdown basis, ``(peak_equity_cents, current_equity_cents)``,
    from the checkpointed block (PnLTracker ``kill_switch``, OCaml
    ``kill_switch_state``); None when the block carries no positive peak.

    The KillSwitch trips on ``(peak - current) / peak`` against its limit (the vol
    scale is 1.0: nothing calls ``set_realized_vol``), and ``rebase_for_paper_reset``
    moves that peak to current equity when a book is re-armed. A window peak taken
    from ``pnl_history`` would still hold the old peak, so it reads a breach the
    kill switch no longer measures; and a true peak older than the window drops out.
    """
    if not isinstance(raw, dict):
        return None
    for key in ("kill_switch", "kill_switch_state"):
        ks = raw.get(key)
        if not isinstance(ks, dict):
            continue
        peak, current = ks.get("peak_equity_cents"), ks.get("current_equity_cents")
        if (
            isinstance(peak, int)
            and not isinstance(peak, bool)
            and isinstance(current, int)
            and not isinstance(current, bool)
            and peak > 0
        ):
            return peak, current
    return None


class LatchUnreadable(Exception):
    """A value ledger's kill-switch checkpoint EXISTS but could not be read as one (#2589):
    an OS error other than its absence, bytes that do not decode, JSON that does not
    parse, or a document that carries no kill-switch latch (the LiveTrader always writes
    ``kill_switch``: ``save_checkpoint(kill_switch_state=...)``).

    Never None, which means "this book persists no latch". Its message names the file
    and the error's CLASS only, never the file's data: it becomes the book's
    ``state_unreadable``."""

    def __init__(self, path: Path, why: str) -> None:
        self.path = path
        self.why = why
        super().__init__(f"{KS_CHECKPOINT_UNREADABLE} ({path.name}: {why})")


class CheckpointMissing(Exception):
    """A book that requires a checkpoint has none to read (#2583): its state file is
    absent (with, for a value ledger, its residual snapshot), a value ledger's own
    kill-switch checkpoint is absent, or the checkpoint carries no state. Its message names
    the files by their project-relative paths only; it becomes the book's
    ``state_missing`` and ``state_unreadable``."""


def missing_checkpoint(book: Book, project_root: Path) -> str | None:
    """Why a book that requires a checkpoint has none on disk, or None (#2583).

    Absent means no file at the path: a state file that is not a regular file is absent
    (it was never one the reader could parse), while a value ledger's kill-switch
    checkpoint that exists as anything is left to :func:`own_latch`, which reads it or
    raises :class:`LatchUnreadable`. A book that does not require a checkpoint is never
    missing one.
    """
    if not book.requires_checkpoint:
        return None
    state = project_root / book.state_file  # type: ignore[operator]  # required: not None
    if not state.is_file():
        if book.fallback_file is None:
            return f"{CHECKPOINT_ABSENT} ({book.state_file})"
        if not (project_root / book.fallback_file).is_file():
            return f"{CHECKPOINT_ABSENT} ({book.state_file}; residual {book.fallback_file})"
    rel = book.kill_switch_file
    if rel is not None and rel != book.state_file and not (project_root / rel).exists():
        return f"{CHECKPOINT_ABSENT} ({rel})"
    return None


def required_books(*, venues: tuple[str, ...] = (PAPER, BROKER_PAPER)) -> tuple[Book, ...]:
    """The live books on ``venues`` that must have a checkpoint (#2583): every halt reader
    reads each one, so a required book with no row is unread, never zero books."""
    return tuple(b for b in enumerate_books(venues=venues) if b.requires_checkpoint)


def own_latch(book: Book, data_root: Path, state_latch: bool | None) -> bool | None:
    """The book's own kill-switch latch: ``state_latch`` (read from its state file),
    or, for a value ledger, its LiveTrader's checkpoint (``kill_switch_file``, under
    ``data_root``).

    Three outcomes, kept apart (#2589):

    * ``True`` / ``False``: the latch was read.
    * ``None``: the book persists no latch here. It is not a value ledger and its state
      carries none, or the ledger's config sets no checkpoint (``equities_252d``), or the
      checkpoint file does not exist. An ABSENT file is not a read failure here: the
      halt readers' reader (``_read_book_state``) makes a required book's absent
      checkpoint its named ``state_missing`` row first (:func:`missing_checkpoint`,
      #2583); the other callers read None as unknown.
    * :class:`LatchUnreadable` (raised): the checkpoint exists and could not be read as
      one. The caller decides what an unread latch is; ``_read_book_state`` makes it
      the book's unreadable row, so every halt reader fails closed on it.
    """
    if book.parser != LEDGER:
        return state_latch
    rel = book.kill_switch_file
    if rel is None or rel == book.state_file:
        return None
    path = data_root / Path(rel).relative_to("data")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:  # ValueError: UnicodeDecodeError
        raise LatchUnreadable(path, type(exc).__name__) from exc
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError) as exc:  # nested past the decoder's depth
        raise LatchUnreadable(path, type(exc).__name__) from exc
    latch = kill_switch_triggered(raw)
    if latch is None:
        shape = "no kill-switch latch" if isinstance(raw, dict) else f"a JSON {type(raw).__name__}"
        raise LatchUnreadable(path, shape)
    return latch


def _num(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def position_is_open(pos: Any) -> bool:
    """Whether a position is open, in its writer's shape: a nonzero ``quantity`` /
    ``net_yes`` / ``shares`` or bare count, or a nonzero ``market_value_cents`` (the
    Alpaca snapshot truncates a fractional ``qty`` to an int, so a 0.5-share holding is
    written as quantity 0 beside its market value: ``paper_equities.py``)."""
    if isinstance(pos, dict):
        return any(
            _num(pos.get(k)) for k in ("quantity", "net_yes", "shares", "market_value_cents")
        )
    return bool(_num(pos)) if not isinstance(pos, bool) else False


def mm_never_sold(state: Any) -> bool:
    """Whether the econ market maker's file can size its positions at all (fold-2 MUST
    1): only while it has never filled a sell. Its writer (``paper_mm_kalshi.py``
    ``_process_fills``) never reduces ``cost_cents`` on a partial sell, zeroes it at
    ``net_yes <= 0``, and recomputes ``avg_entry_cents`` from that stale cost on a
    rebuy: buy 10@40, sell 5, buy 5@60 writes cost 700 / avg 70 for a true basis of
    500, a state indistinguishable from a fresh 10@70. ``ask_fills`` counts every
    sell from 0 (its fresh state), so on the writer's NORMAL paths 0 means every
    position is a pure buy. Its shadow-failure path is the exception: a failed
    shadow-ledger append raises inside ``_shadow_ledger_realized`` (an undefined
    ``fill``, ``paper_mm_kalshi.py:500-508``) after realized P&L is booked but before
    ``net_yes`` is reduced or ``ask_fills`` is bumped, so a sell can leave 0 behind.
    That writer bug is tau's own follow-up (B1 R3); this reader claims only what the
    normal paths write."""
    value = state.get("ask_fills") if isinstance(state, dict) else None
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


def position_exposure_cents(pos: Any, *, mm_never_sold: bool = False) -> int | None:
    """One position's gross exposure in cents, read in its WRITER's shape; None when
    the file does not carry what sizing it needs (never a guessed price or x1).

    - the Alpaca snapshot: its own ``market_value_cents``; an exported
      ``notional_cents`` likewise;
    - the econ market maker: a flat position is 0; an open one is sized only in a book
      that has never sold (``mm_never_sold``, from :func:`mm_never_sold`) and only when
      ``cost_cents == net_yes x avg_entry_cents`` to the writer's float rounding; every
      other state (a short, a reduced long, a reduce-then-rebuy) is unknown;
    - a value ledger holding: ``shares`` x its dollar mark (else ``entry_price``);
    - a PnLTracker or OCaml position: ``quantity`` x its cents price (``avg_price_cents``
      / ``entry_price_cents`` / ``price_cents``, else the first FIFO fill's) x its
      ``multiplier``. A position that CARRIES a multiplier key set to None (an OCaml
      option or future whose spec has none) is unknown; a PnLTracker position carries
      none and counts as one unit, as it always has (the futures multiplier is
      risk-02, outside B1);
    - the copy trader's bare share count: unknown (no price in the file).
    """
    if not isinstance(pos, dict):
        return None
    for key in ("market_value_cents", "notional_cents"):
        if pos.get(key) is not None:
            v = _num(pos[key])
            return None if v is None else int(abs(round(v)))
    if "net_yes" in pos:
        qty = _num(pos.get("net_yes"))
        if qty == 0:
            return 0
        avg, cost = _num(pos.get("avg_entry_cents")), _num(pos.get("cost_cents"))
        if not mm_never_sold or qty is None or qty < 0 or avg is None or cost is None:
            return None
        if abs(cost - qty * avg) > 0.5:
            return None
        # The writer's cost is an integer sum of price x qty, and avg = cost / qty, so
        # sizing by net x avg would round to the same cents (0 of 281,529
        # writer-reachable states differ: B1 R3); cost is the writer's own figure.
        return int(round(cost))
    if "shares" in pos:
        shares = _num(pos.get("shares"))
        mark = _num(pos.get("mark") or pos.get("mark_price") or pos.get("entry_price"))
        if shares is None or mark is None:
            return None
        return int(abs(round(shares * mark * 100)))
    qty = _num(pos.get("quantity"))
    if qty is None:
        return None
    price = _num(
        pos.get("avg_price_cents") or pos.get("entry_price_cents") or pos.get("price_cents")
    )
    if price is None:
        fills = pos.get("fills_fifo") or []
        price = _num(fills[0][0]) if fills and isinstance(fills[0], list) and fills[0] else None
    if price is None:
        return None
    if "multiplier" in pos:
        mult = _num(pos.get("multiplier"))
        if mult is None:
            return None
    else:
        mult = 1.0
    return int(abs(round(qty * price * mult)))


def enumerate_books(*, venues: tuple[str, ...] = (PAPER, BROKER_PAPER)) -> tuple[Book, ...]:
    """The live books every dashboard reader shows, in display order (never a retired
    one: :data:`RETIRED_BOOKS` is listed only in the Strategies page's Retired group)."""
    return tuple(b for b in BOOKS if b.venue in venues)


def dd_limit(book: Book, project_root: Path) -> tuple[float | None, str]:
    """The book's configured drawdown limit (a FRACTION) and where it came from (K1).

    Read from the config the book's risk engine runs (``[risk] max_drawdown_pct``;
    ``trader_config`` when the trading process is not the state writer), never a page
    constant. A RiskManager book whose config omits the key runs on the RiskManager
    default (``RiskConfig``). A script-run book has no limit at all, whatever its
    config says, because nothing reads it. Every other case is a limit the engine HAS
    and the dashboard cannot read, so its source starts with :data:`UNASSESSED_PREFIX`:
    a missing or unparseable config, an OCaml config without the key (no Python
    default applies to it), or a book whose engine reads its limits elsewhere.
    """
    if not book.risk_engine:
        return None, "no risk engine reads a [risk] section"
    if book.limits_elsewhere is not None:
        return None, f"{UNASSESSED_PREFIX}{book.limits_elsewhere}"
    config = book.trader_config or book.config
    path = book.config_path(project_root, config)
    if path is None:
        return None, f"{UNASSESSED_PREFIX}no config"
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"{UNASSESSED_PREFIX}{config} not found"
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None, f"{UNASSESSED_PREFIX}{CONFIG_UNREADABLE}"
    risk = cfg.get("risk")
    value = risk.get("max_drawdown_pct") if isinstance(risk, dict) else None
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value), f"{config} [risk] max_drawdown_pct"
    if book.parser == OCAML:
        return None, f"{UNASSESSED_PREFIX}{config} declares no [risk] max_drawdown_pct"
    from sibyl.config.schema import RiskConfig

    return (
        RiskConfig().max_drawdown_pct,
        f"RiskConfig default ({config} declares no [risk] max_drawdown_pct)",
    )


def book_for_config(config: Any) -> Book | None:
    """The live book whose trader runs ``config`` (an audit row's ``book_config``: the
    ``--config`` its ExecStart names), or None."""
    if not isinstance(config, str) or not config:
        return None
    for book in BOOKS:
        if config in {book.trader_config, book.config} - {None}:
            return book
    return None


def book_for_strategy(strategy: str) -> Book | None:
    """The LIVE book a Strategies/Settings/halt key names (``paper_<key>`` or ``<key>``)."""
    key = strategy.removeprefix("paper_")
    for book in BOOKS:
        if book.key == key:
            return book
    return None
