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
  the copy trader. That halt only LOGS unless the book's config sets
  ``[risk] enforce_data_quality_halt = true`` (:func:`dq_halt_mode`); no book's does
  today, and the copy trader's RiskManager never reads the flag;
- ``ipc_halt_json``: the IPC ``/tmp/sibyl-dx/halt.json`` (``ocaml/lib/trading/trader.ml``),
  which the ChatOps ``/halt`` consumer writes (``risk/halt_consumer.py``): DX;
- ``none``: no halt file at all: the econ market maker and VRP scripts (no RiskManager),
  and the six value-ledger books, whose strategy is headless (``equities_value.py``
  returns no signal, so nothing reaches ``check_signal``).

``tests/unit/monitoring/test_dashboard_books.py`` ties each value to the book's unit and
fails if a new reader of any of these files appears without a table edit.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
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

#: The directory the gmk-only configs live in (``/etc/sibyl/*.toml``); tests point it
#: elsewhere.
ETC_SIBYL = Path("/etc/sibyl")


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


def _ledger(horizon: str, unit: str, config: str, ledger: str) -> Book:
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
    )


#: The 20 live books, in display order.
BOOKS: tuple[Book, ...] = (
    Book("economics", "economics", "Economics", "data/paper_economics_state.json",
         "sibyl-paper-economics", "configs/paper_economics.toml"),
    # scripts/paper_mm_kalshi.py's default path; its MarketMaker uses no RiskManager.
    Book("mm_economics", "economics", "Econ MM", "data/paper_mm_economics_state.json",
         "sibyl-paper-econ-mm", None, halt_reader=HALT_READER_NONE),
    Book("futures", "futures", "Futures", "data/paper_futures_state.json",
         "sibyl-paper-futures", "configs/paper_futures.toml"),
    Book("futures_commodity", "futures", "Futures (Commodity/FX)",
         "data/paper_futures_commodity_state.json", "sibyl-paper-futures-commodity",
         "configs/paper_futures_commodity.toml"),
    Book("mlb", "mlb", "MLB", "data/paper_mlb_state.json",
         "sibyl-paper-mlb", "/etc/sibyl/paper-mlb.toml"),
    Book("nhl", "nhl", "NHL", "data/paper_nhl_state.json",
         "sibyl-paper-nhl", "/etc/sibyl/paper_nhl.toml"),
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
         "sibyl-paper-vrp", "/etc/sibyl/paper_vrp.toml", halt_reader=HALT_READER_NONE),
    # The config sets no checkpoint_path; copy_cli writes the state itself (copy_cli.py,
    # /opt/sibyl/shared/state, which is the data/ directory on gmk).
    Book("copy_trader", "copy", "Copy trader", "data/paper_copy_trader_state.json",
         "sibyl-paper-copy-trader", "/etc/sibyl/paper_copy_trader.toml",
         dq_flag_honoured=False),  # copy_cli builds RiskManagerConfig without the flag
    # The Alpaca paper account's snapshot (scripts/paper_equities.py, via the equities
    # rebalance/snapshot units): broker-paper, never a simulated paper book.
    # Its orders are placed by sibyl-equities-paper (a LiveTrader: the data-quality
    # halt) and the monthly sibyl-equities-rebalance script (no halt read); its config
    # persists no checkpoint, so the book's state is the snapshot's.
    Book("equities", "equities", "Equities (Alpaca paper account)",
         "data/paper_equities_state.json", "sibyl-equities-snapshot", None,
         venue=BROKER_PAPER,
         trader_units=("sibyl-equities-paper", "sibyl-equities-rebalance"),
         trader_config="/etc/sibyl/paper-equities-alpaca.toml"),
    _ledger("30d", "sibyl-paper-equities-30d", "configs/paper_equities_30d.toml",
            "equities_value_30d_ledger.json"),
    _ledger("60d", "sibyl-paper-equities-60d", "configs/paper_equities_60d.toml",
            "equities_value_60d_ledger.json"),
    _ledger("90d", "sibyl-paper-equities-90d", "configs/paper_equities_90d.toml",
            "equities_value_90d_ledger.json"),
    _ledger("120d", "sibyl-paper-equities-120d", "configs/paper_equities_120d.toml",
            "equities_value_120d_ledger.json"),
    _ledger("250d", "sibyl-paper-equities-250d", "configs/paper_equities_250d.toml",
            "equities_value_250d_ledger.json"),
    # The primary book's ledger carries no horizon token; its strategy holds 252d.
    _ledger("252d", "sibyl-paper-equities", "configs/paper_equities.toml",
            "equities_value_ledger.json"),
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
#: sibyl-paper-harvester is not found in either scope.
RETIRED_BOOKS: tuple[Book, ...] = (
    Book("crypto", "crypto", "Crypto", "data/paper_crypto_state.json",
         "sibyl-paper-crypto", None, retired=True),
    Book("harvester", "harvester", "Harvester", "data/paper_harvester_state.json",
         "sibyl-paper-harvester", None, retired=True),
    Book("weather_fx", "weather", "Weather FX", "data/paper_weather_fx_state.json",
         "sibyl-paper-weather-fx", None, retired=True),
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


def risk_config(book: Book, project_root: Path) -> dict[str, Any] | None:
    """The ``[risk]`` section of the config the book's halt-reading process runs, or
    None when there is none or it cannot be read."""
    path = book.config_path(project_root, book.trader_config or book.config)
    if path is None:
        return None
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    risk = cfg.get("risk")
    return risk if isinstance(risk, dict) else {}


def dq_halt_mode(book: Book, project_root: Path) -> str | None:
    """Whether the book's data-quality halt STOPS a signal (:data:`DQ_ENFORCED`) or only
    logs one (:data:`DQ_LOGGED_ONLY`); None for a book that reads no DQ halt, or whose
    config cannot be read. ``enforce_data_quality_halt`` defaults to False
    (``RiskConfig``), and the copy trader's RiskManager never reads it."""
    if book.halt_reader != HALT_READER_DQ:
        return None
    if not book.dq_flag_honoured:
        return DQ_LOGGED_ONLY
    risk = risk_config(book, project_root)
    if risk is None:
        return None
    return DQ_ENFORCED if risk.get("enforce_data_quality_halt") is True else DQ_LOGGED_ONLY


def kill_switch_triggered(raw: Any) -> bool | None:
    """Whether a checkpoint's own kill switch is LATCHED; None when it carries none.

    The shapes differ by writer: PnLTracker ``kill_switch.triggered``, the market
    maker's ``active``, the OCaml engine's ``kill_switch_state.killed``, and the copy
    trader's top-level ``kill_switch_active``.
    """
    if not isinstance(raw, dict):
        return None
    flags: list[Any] = []
    for key in ("kill_switch", "kill_switch_state"):
        ks = raw.get(key)
        if isinstance(ks, dict):
            flags.extend(ks[k] for k in ("triggered", "active", "killed") if k in ks)
    if "kill_switch_active" in raw:
        flags.append(raw["kill_switch_active"])
    if not flags:
        return None
    return any(bool(f) for f in flags)


def _num(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def position_exposure_cents(pos: Any) -> int | None:
    """One position's gross exposure in cents, read in its WRITER's shape; None when
    the file does not carry what sizing it needs (never a guessed price or x1).

    - the Alpaca snapshot: its own ``market_value_cents``; an exported
      ``notional_cents`` likewise;
    - the econ market maker: ``cost_cents`` (else ``net_yes`` x ``avg_entry_cents``);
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
        cost = _num(pos.get("cost_cents"))
        if cost is not None:
            return int(abs(round(cost)))
        qty, avg = _num(pos.get("net_yes")), _num(pos.get("avg_entry_cents"))
        return None if qty is None or avg is None else int(abs(round(qty * avg)))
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


def book_for_strategy(strategy: str) -> Book | None:
    """The LIVE book a Strategies/Settings/halt key names (``paper_<key>`` or ``<key>``)."""
    key = strategy.removeprefix("paper_")
    for book in BOOKS:
        if book.key == key:
            return book
    return None
