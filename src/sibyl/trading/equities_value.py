"""Per-cycle value-rebalance strategy for equities holding-horizon paper soak.

The 6 ``sibyl-paper-equities*`` services (base + ``-30d/-60d/-90d/-120d/-250d``)
cannot trade through the normal ``DirectionalStrategy`` path: that path is a
prediction-market tool (it discards any price outside 1-99¢, so dollar-priced
stocks yield no signal) and v7 is a cross-sectional LambdaRank that returns an
unbounded rank score, not a probability. Equities need the
"rank the whole universe → pick top-N → rebalance" path.

This strategy is **self-contained and headless**: each poll cycle it scores the
universe with the configured model, builds the top-N value portfolio, force-exits
any holding older than ``max_holding_days``, rebalances its own *dollar* NAV
ledger (persisted to a per-horizon JSON state file), marks-to-market off the same
EquityDataStore closes the scoring uses, and returns ``[]``. It places **zero**
broker orders, so it never touches — and can never conflict with — Festina's
shared Alpaca paper book. The only variable across the 6 services is
``max_holding_days`` (the holding horizon under test); they share ``models/
equities_v7``.

Festina (weekly conviction-composite on the real Alpaca account) and these
services (raw-model across 5 holding horizons on isolated books) are deliberately
distinct experiments.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import logging
import math
import os
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import IO, Any

from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)

#: The JSON keys _save_ledger owns. Anything else found in the state file is
#: preserved verbatim across rewrites (forward-compat: a newer build's field or
#: an operator annotation must not be silently destroyed by this build's save).
_LEDGER_KNOWN_KEYS = frozenset(
    {
        "cash",
        "holdings",
        "nav_history",
        "realized_cents",
        "cycle_seq",
        "max_holding_days",
        "model_dir",
    }
)


def _max_seq_from_adjustment_keys(keys: Iterable[str]) -> int:
    """Highest ``cycle_seq`` recoverable from NEW-shape adjustment keys.

    The new shape (#1799 panel round) is ``adjustment|<ticker>|<seq>`` —
    exactly 3 segments with an integer third. Legacy rows are 4-segment
    (``adjustment|<ticker>|<ISO-date>|<disc>``) and parse to nothing here;
    their keyspace is disjoint from the new shape (3 pipes vs 2), so they can
    neither collide with new keys nor contribute a bogus floor. Returns 0 when
    nothing parses (no new-shape history ⇒ no floor to enforce).
    """
    best = 0
    for key in keys:
        parts = key.split("|")
        if len(parts) != 3 or parts[0] != "adjustment":
            continue
        try:
            best = max(best, int(parts[2]))
        except ValueError:
            continue
    return best


def _pg_adjustment_seq_floor(
    domain: str, *, account: str = "paper", db: object | None = None
) -> int | None:
    """The 6/6 restore hole (Kimi's fix, #1799 panel round): max ``cycle_seq``
    already minted into PG by this ``(domain, account)`` book's new-shape
    adjustment keys. ``_load_ledger`` resumes from ``max(persisted, floor)`` so
    a checkpoint restored from backup (or deleted outright) cannot re-mint
    seqs whose keys already exist — the silent-DROP direction of a rollback.

    ``None`` = PG unavailable / query failed (fail-soft: the caller keeps the
    persisted seq). Under pytest with no injected ``db`` this refuses the
    ambient pool and returns ``None`` — same rationale as
    ``paper_ledger.AmbientDbWriteUnderTest`` but fail-soft, since this is a
    read and a raise here would put a diagnostic on the boot path.
    """
    if db is None and os.environ.get("PYTEST_CURRENT_TEST") and "pytest" in sys.modules:
        return None
    try:
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        with db.transaction() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
            cur.execute(
                "SELECT idempotency_key FROM paper_ledger_events "
                "WHERE domain = %s AND account = %s AND event_type = 'adjustment'",
                (domain, account),
            )
            rows = cur.fetchall() or []
        return _max_seq_from_adjustment_keys(str(r[0]) for r in rows)
    except Exception:  # noqa: BLE001 — a boot-time diagnostic must not brick the book
        logger.debug("equities_value: PG seq-floor probe failed (fail-soft)", exc_info=True)
        return None


class ShadowLedgerGateUnset(BaseException):
    """Refusal to start: the shadow gate is UNSET on a book that has history.

    Deliberately a ``BaseException``, not an ``Exception``, and for the reason
    this codebase already documents on ``paper_ledger.AmbientDbWriteUnderTest``:
    fail-soft ``except Exception`` handlers are everywhere on the shadow path,
    and a refusal that any of them can swallow is a silently inert guard --
    exactly the failure mode being fixed. A ``BaseException`` passes through
    ``except Exception`` untouched and reaches the supervisor.

    It is a REFUSAL, not an error condition. The book is not broken; it is
    declining to trade in a configuration where it cannot keep its two stores in
    step. The message always names the way out.
    """


@dataclass
class EquitiesValueConfig:
    """Configuration for :class:`EquitiesValueRebalanceStrategy`."""

    model_dir: str = "models/equities_v7"
    top_n: int = 20
    max_holding_days: int = 252  # the per-horizon knob (30/60/90/120/250)
    min_piotroski: int = 5
    min_altman_z: float = 2.0
    max_sector_pct: float = 0.25
    include_adrs: bool = False
    bankroll_dollars: float = 25_000.0
    # Round-trip transaction cost in basis points, charged per side on traded
    # notional. Non-zero keeps the horizon comparison honest — shorter horizons
    # churn more, so a free book would flatter 30d over 250d.
    round_trip_cost_bps: float = 5.0
    state_path: str = ""  # per-horizon ledger JSON; required for persistence


@dataclass
class _Ledger:
    """The isolated dollar book: cash + per-ticker lots + NAV history."""

    cash: float
    holdings: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )  # ticker -> {shares, entry_price, entry_date}
    nav_history: list[dict[str, Any]] = field(
        default_factory=list
    )  # [{date, nav, cash, n_holdings}]
    # Accumulated REALIZED P&L in integer cents (closed-lot gains/losses net of
    # the sell-side transaction cost). Tracked so the cohort book can publish an
    # ADR-013 residual snapshot + emit matching 'adjustment' ledger events — see
    # _emit_realized / _write_residual_snapshot. Σ(emitted adjustments) is kept
    # exactly equal to this field, so fold_realized_matches reconciles to 0.
    realized_cents: int = 0
    # Persisted per-book cycle ordinal (#1799): the idempotency discriminator
    # for shadow 'adjustment' events — monotonic FOREVER per book (never resets
    # daily; the key carries no date). Incremented once per rebalance cycle and
    # saved with the ledger (rollback of the seq is atomic with rollback of the
    # holdings — same file, same save), so a same-day SECOND realization of one
    # ticker (aged exit → re-buy → later-cycle exit) mints a distinct key,
    # while replays of ONE cycle (crash replay, staggered processes — the #41
    # double-fire) load the same persisted seq and dedup. See _emit_realized.
    cycle_seq: int = 0


class EquitiesValueRebalanceStrategy(TradingStrategy):
    """Cycle-driven value rebalancer over an isolated dollar NAV ledger."""

    def __init__(
        self,
        ev_config: EquitiesValueConfig,
        config: StrategyConfig | None = None,
    ) -> None:
        super().__init__(config)
        self._ev = ev_config
        # Per-cycle ledger<->log reconciliation state. Initialised here as well
        # as at cycle start so a direct _sell_all/_sell_partial call outside
        # generate_cycle_signals cannot AttributeError on the shadow path.
        self._realized_at_cycle_start = 0
        self._emitted_this_cycle = 0
        self._unemitted_this_cycle: list[tuple[str, int, str]] = []
        self._keys_attempted_this_cycle: set[str] = set()
        self._emit_failed_this_cycle = False
        self._pending_emissions: list[tuple[str, int, datetime, str]] = []
        self._cycle_start_snapshot: _Ledger | None = None
        self._consecutive_blocked_cycles = 0
        # One-shot latch: see _reconcile_cycle_emissions' shadow-off branch.
        self._warned_shadow_off = False
        self._ledger = self._load_ledger()
        self._reconcile_boot_realized()

    @property
    def name(self) -> str:
        return f"equities_value_{self._ev.max_holding_days}d"

    async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):  # type: ignore[override]
        # Tick-driven path is unused — this strategy rebalances once per cycle.
        return []

    # ------------------------------------------------------------------ #
    #  Ledger persistence                                                #
    # ------------------------------------------------------------------ #

    def _load_ledger(self) -> _Ledger:
        """Load the persisted book, or a fresh one when no file exists.

        Two hardening layers (#1799 panel round):

        * **Fail-closed on corruption** (fix 3): a file that EXISTS but cannot
          be parsed does NOT silently become a fresh book — a fresh book means
          ``cycle_seq=0``, and re-minting seq 0.. over rows already in PG turns
          every subsequent realization into a silently-dropped DUPLICATE (the
          colliding-key fountain). We log CRITICAL, mark the book corrupt, and
          ``generate_cycle_signals`` refuses every cycle until an operator
          repairs/moves the file. ``TypeError`` is in the tuple deliberately:
          ``"cycle_seq": null`` → ``int(None)`` raises it (DeepSeek).
        * **PG seq floor** (fix 2, the 6/6 restore hole): a checkpoint restored
          from backup carries an OLD seq; resuming from it re-mints keys that
          already exist and the silent-DROP direction returns. The floor is the
          max seq recoverable from this book's PG adjustment keys; we resume
          from ``max(persisted, floor)``. When persisted < floor we WARN — a
          restore happened and its ledger↔checkpoint divergence needs the (not
          yet written) restore-reconciliation runbook: the floor only guards
          the SEQ, not the content of the events replayed under it.

        Unknown JSON keys are preserved for the next ``_save_ledger``.
        """
        self._ledger_corrupt = False
        self._ledger_extra: dict[str, Any] = {}
        path = self._ev.state_path
        ledger: _Ledger | None = None
        if path and Path(path).is_file():
            try:
                raw = json.loads(Path(path).read_text())
                if not isinstance(raw, dict):
                    raise ValueError(f"ledger root is {type(raw).__name__}, expected object")
                ledger = _Ledger(
                    cash=float(raw.get("cash", self._ev.bankroll_dollars)),
                    holdings=dict(raw.get("holdings", {})),
                    nav_history=list(raw.get("nav_history", [])),
                    realized_cents=int(raw.get("realized_cents", 0)),
                    cycle_seq=int(raw.get("cycle_seq", 0)),
                )
                self._ledger_extra = {k: v for k, v in raw.items() if k not in _LEDGER_KNOWN_KEYS}
            except (json.JSONDecodeError, OSError, ValueError, TypeError):
                logger.critical(
                    "equities_value: ledger %s exists but is UNREADABLE — refusing to "
                    "trade this book (fail-closed). Starting fresh would reset cycle_seq "
                    "to 0 and mint idempotency keys colliding with rows already in PG "
                    "(silent drop). Repair or move the file, then restart.",
                    path,
                    exc_info=True,
                )
                self._ledger_corrupt = True
                return _Ledger(cash=self._ev.bankroll_dollars)
        if ledger is None:
            ledger = _Ledger(cash=self._ev.bankroll_dollars)
        floor = _pg_adjustment_seq_floor(self._ledger_domain)
        if floor is None:
            logger.debug(
                "equities_value(%s): PG seq floor unavailable — keeping persisted "
                "cycle_seq %d (fail-soft)",
                self._ledger_domain,
                ledger.cycle_seq,
            )
        elif floor > ledger.cycle_seq:
            logger.warning(
                "equities_value(%s): persisted cycle_seq %d < PG floor %d — the state "
                "file is OLDER than the ledger (restored from backup, or deleted and "
                "recreated). Resuming from the floor so no key is re-minted (silent-"
                "drop guard). The events between the two seqs need operator review: "
                "this is the restore-reconciliation runbook gap — the floor guards the "
                "seq, not the content replayed under it.",
                self._ledger_domain,
                ledger.cycle_seq,
                floor,
            )
            ledger.cycle_seq = floor
        return ledger

    def _save_ledger(self) -> None:
        path = self._ev.state_path
        if not path:
            return
        if self._ledger_corrupt:
            # Never overwrite a corrupt-but-present checkpoint: the unreadable
            # file is both the evidence and the only local copy of the seq.
            logger.critical("equities_value: refusing to overwrite corrupt ledger %s", path)
            return
        payload = {
            # Unknown keys first so the known keys below always win on clash.
            **self._ledger_extra,
            "cash": self._ledger.cash,
            "holdings": self._ledger.holdings,
            "nav_history": self._ledger.nav_history[-512:],  # bound growth
            "realized_cents": self._ledger.realized_cents,
            "cycle_seq": self._ledger.cycle_seq,
            "max_holding_days": self._ev.max_holding_days,
            "model_dir": self._ev.model_dir,
        }
        parent = Path(path).parent
        parent.mkdir(parents=True, exist_ok=True)
        # UNIQUE temp name per save (mkstemp), then atomic os.replace. A fixed
        # shared "<path>.tmp" is a race: two writers interleave and one renames
        # the other's half-written file into place (OpenAI, #1799 panel round).
        fd, tmp_name = tempfile.mkstemp(
            dir=str(parent), prefix=f"{Path(path).name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(payload, indent=2))
            os.replace(tmp_name, path)  # atomic
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    # ------------------------------------------------------------------ #
    #  ADR-013 shadow ledger: residual 'adjustment' producer             #
    # ------------------------------------------------------------------ #
    #
    # The cohort book is a dollar/NAV book with fractional shares — it does NOT
    # map to the integer-cents PnLTracker fill fold the LiveTrader books use.
    # So, like the base equities Alpaca book, it is a RESIDUAL book: it emits an
    # 'adjustment' event carrying the realized delta on every close/trim, and
    # publishes a residual snapshot (``realized_pnl_cents`` only, NO cash_cents)
    # at the soak's key path. The soak then folds realized-only
    # (fold_realized_matches) and Σ(adjustments) == snapshot realized by
    # construction. Tag is the cohort domain (``equities_<H>d``) so it lands in
    # the same bucket the soak folds — _resolve_ledger_domain (contract-based)
    # cannot produce a horizon suffix, so this producer owns its tag.

    @property
    def _ledger_domain(self) -> str:
        return f"equities_{self._ev.max_holding_days}d"

    def _residual_snapshot_path(self) -> Path | None:
        """The ADR-013 soak key for this cohort book —
        ``data/paper_equities_<H>d_state.json`` next to the strategy's dollar
        ledger. ``None`` when no state_path is configured."""
        if not self._ev.state_path:
            return None
        return (
            Path(self._ev.state_path).parent
            / f"paper_equities_{self._ev.max_holding_days}d_state.json"
        )

    #: Explicit values that mean "deliberately not mirroring". Anything here is
    #: an ASSERTION by the operator and is honoured without argument; it is the
    #: ABSENCE of the variable that is treated as unknown intent (#2012).
    _SHADOW_OFF_VALUES: frozenset[str] = frozenset({"0", "off", "false", "no", "disabled"})

    @staticmethod
    def _shadow_setting() -> str:
        """Tri-state: ``on`` | ``off`` | ``unset``.

        The old test was ``os.environ.get(...) != "1"``, which collapsed "the
        operator turned this off" and "nobody said" into one branch. That is the
        implicit bypass #2012 is about: a production daemon that never had the
        variable, or lost it across a restart, mirrored NOTHING while advancing
        its checkpoint -- the largest possible divergence, given the weakest
        response. Absence is not permission.
        """
        raw = (os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") or "").strip().lower()
        if not raw:
            return "unset"
        if raw in EquitiesValueRebalanceStrategy._SHADOW_OFF_VALUES:
            return "off"
        if raw in {"1", "on", "true", "yes", "enabled"}:
            return "on"
        # PANEL-FOUND (6/7, CRITICAL) -- and introduced by this very commit. An
        # earlier revision returned "off" for anything unrecognised, so a typo
        # (`tru`, `2`) took the branch that DISABLES the guard and logged "off by
        # operator assertion, not by accident" -- a claim the code cannot
        # support. Worse, `disabled` was a recognised OFF while `enabled` was not
        # a recognised ON, so the most natural affirmative anyone would type
        # turned the guard off. That is the same ambiguity-means-permitted class
        # this commit exists to close, one layer in.
        return "invalid"

    def _refuse_boot_unset_shadow(self) -> None:
        """Startup refusal when the gate is UNSET and this book has history.

        Placement is startup, not per-cycle, and the reason is structural rather
        than stylistic: the environment is fixed at exec, so this condition is a
        process-lifetime CONSTANT. A boot check is therefore complete, not a
        sample -- and a per-cycle refusal would leave systemd showing a healthy
        running unit while the book computed and silently declined to save,
        which is the shape that let the original gap run for weeks.

        The evidence is the book's own log. No profile concept, no second
        variable: a host that has been mirroring has rows, a fresh laptop has
        none.

        THREE-VALUED, deliberately. An earlier draft read a row COUNT and would
        have fail-softed a PG error to "no rows" -- inverting the guard on the
        exact path it exists for. Unknown is not empty.

        KNOWN AND ACCEPTED GAP: a brand-new cohort with zero rows is not
        protected on its first run, and with the gate off it never accumulates
        the first row that would arm this. That hole is structural to an
        evidence-based trigger and is not closed here; the checkpoint clause
        below catches it from the SECOND boot, and the daily soak within a day.
        """
        from sibyl.learning.paper_ledger import load_events

        try:
            events = load_events(self._ledger_domain, account="paper")
            rows = len(events)
        except Exception as exc:
            raise ShadowLedgerGateUnset(
                f"equities_value({self._ev.max_holding_days}d): "
                "SIBYL_PAPER_LEDGER_SHADOW is unset and the shadow log could not "
                f"be read ({exc!r}), so it is UNKNOWN whether this book has been "
                "mirroring. Refusing to start: an unreadable log is not evidence "
                "of an empty one. Set SIBYL_PAPER_LEDGER_SHADOW=1 to mirror, or "
                "=off to run deliberately without it."
            ) from exc

        if rows:
            raise ShadowLedgerGateUnset(
                f"equities_value({self._ev.max_holding_days}d): "
                f"SIBYL_PAPER_LEDGER_SHADOW is unset but this book already has "
                f"{rows} rows in the shadow log. It HAS been mirroring, so "
                "running without it would advance the checkpoint past a log that "
                "receives nothing -- the -5906c failure (#2007), which cannot be "
                "repaired because the checkpoint keeps no per-realization detail. "
                "Set SIBYL_PAPER_LEDGER_SHADOW=1 to resume mirroring, or =off if "
                "that is deliberate (a restored dump, a reseed)."
            )

        if self._ledger.realized_cents:
            # Rows can be truncated; the checkpoint survives. Without this a
            # reseed-to-empty would silently disarm the guard, because the
            # evidence IS the protected asset.
            raise ShadowLedgerGateUnset(
                f"equities_value({self._ev.max_holding_days}d): "
                "SIBYL_PAPER_LEDGER_SHADOW is unset, the shadow log is EMPTY, but "
                f"the checkpoint carries {self._ledger.realized_cents}c of realized "
                "P&L the empty log cannot explain. Refusing to start. Set "
                "SIBYL_PAPER_LEDGER_SHADOW=1, or =off if this is deliberate."
            )

        logger.warning(
            "equities_value(%dd): SIBYL_PAPER_LEDGER_SHADOW is unset and this book "
            "has no shadow history (0 rows, 0c realized) — proceeding, but the "
            "ledger<->log guard is DORMANT. Set it to 1 before this book trades "
            "anything you intend to measure.",
            self._ev.max_holding_days,
        )

    def _reconcile_boot_realized(self) -> None:
        """Boot-time ledger<->checkpoint reconcile — the shared helper the
        SIBLING residual books have always used and this one never called.

        ``reconcile_realized_checkpoint`` is used by ``scripts/paper_vrp.py``
        and ``scripts/paper_mm_kalshi.py``; the equities cohort books were the
        only residual producers without it, so their sole alarm was the daily
        soak. That is why a -1242c gap (PR #1844) could grow to -5906c with
        nothing noticing in between.

        Detection only. ADR-013 keeps the checkpoint canonical: on a mismatch
        the helper WARNs with both totals and returns the checkpoint unchanged
        unless ``SIBYL_PAPER_LEDGER_CANONICAL=1``. We deliberately DISCARD the
        return rather than adopting it -- adopting here would silently rewrite
        this book's realized total on the next boot, which is the one thing an
        append-only reconciliation gate must never do on its own.
        """
        setting = self._shadow_setting()
        if setting == "invalid":
            raise ShadowLedgerGateUnset(
                f"equities_value({self._ev.max_holding_days}d): "
                f"SIBYL_PAPER_LEDGER_SHADOW={os.environ.get('SIBYL_PAPER_LEDGER_SHADOW')!r} "
                "is not a value this understands. A typo is neither an assertion "
                "nor an enablement, so it is refused rather than guessed. Use one "
                "of 1/on/true/yes/enabled, or 0/off/false/no/disabled."
            )
        if setting == "unset":
            # Raises to refuse startup; returns only when the book is genuinely
            # fresh. Deliberately OUTSIDE the try below -- this is a refusal, not
            # a diagnostic, and must not be swallowed by the fail-soft handler.
            self._refuse_boot_unset_shadow()
            return
        if setting == "off":
            logger.warning(
                "equities_value(%dd): shadow log explicitly DISABLED — the "
                "ledger<->log guard is off by operator assertion, not by accident.",
                self._ev.max_holding_days,
            )
            return
        try:
            from sibyl.learning.paper_ledger import reconcile_realized_checkpoint

            reconcile_realized_checkpoint(
                self._ledger_domain,
                self._ledger.realized_cents,
                account="paper",
                log_name=__name__,
            )
        except Exception:  # pragma: no cover — a boot diagnostic must not brick the book
            # PANEL-FOUND: DEBUG here is strictly LESS observable than not
            # calling the helper at all -- an operator at INFO would see silence
            # and read it as "reconciled clean". Fail-soft, but say so.
            logger.warning(
                "equities_value(%dd): boot ledger<->checkpoint reconcile FAILED — "
                "this book is unreconciled at boot; the daily soak remains the "
                "only alarm",
                self._ev.max_holding_days,
                exc_info=True,
            )

    #: Reasons that mean the shadow log genuinely FAILED to take a realization,
    #: as opposed to the log being switched off. Only these block the
    #: checkpoint (#1845) — a shadow-off host has no log to stay in sync with.
    #: Consecutive refused cycles before the log says WEDGED rather than
    #: repeating the same per-cycle CRITICAL.
    BLOCKED_CYCLES_BEFORE_WEDGED: int = 3

    _BLOCKING_UNEMITTED: frozenset[str] = frozenset(
        {"append_error", "append_exception", "key_collision"}
    )

    def _note_unemitted(self, ticker: str, realized_cents: int, why: str) -> None:
        """Record a realization the authoritative accumulator took but the log
        did not, so the end-of-cycle reconcile can name it."""
        self._unemitted_this_cycle.append((ticker, realized_cents, why))
        # `unknown_outcome:<x>` is prefixed with the offending value, so match
        # on the prefix: an enum member nobody has handled must block, not be
        # quietly assumed benign.
        if why in self._BLOCKING_UNEMITTED or why.startswith("unknown_outcome"):
            self._emit_failed_this_cycle = True

    def _reconcile_cycle_emissions(self) -> None:
        """Assert the invariant this module has only ever ASSERTED: that
        Σ(emitted adjustments) tracks ``realized_cents``.

        The claim at the top of ``_Ledger`` ("Σ(emitted adjustments) is kept
        exactly equal to this field, so fold_realized_matches reconciles to 0")
        had no enforcing mechanism, and ``_emit_realized`` can fail to land four
        ways of which only ONE warned. The consequence was observed: this book
        carried a -1242c gap parked by PR #1844, which then GREW to -5906c, and
        nothing in the logs says which cycle or which ticker opened either.

        Detection only -- it never mutates the ledger and never raises. The
        checkpoint stays canonical per ADR-013; the point is that a gap becomes
        attributable in the cycle that opens it instead of surfacing days later
        as an anonymous fold<checkpoint soak mismatch.

        SCOPE (panel-raised, verified rather than assumed): this covers
        realizations that happen INSIDE a cycle. ``_sell_all``/``_sell_partial``
        are private and, as of this commit, have no caller outside
        ``generate_cycle_signals`` -- confirmed by grep across src/ and
        scripts/ -- so there is no out-of-cycle path to miss. A future
        flatten-on-halt or kill-switch liquidation that calls them directly
        WOULD be invisible here (its realization lands between cycles and the
        next cycle's reset excludes it from both sides, so it nets to zero
        rather than false-positiving). Such a caller must reconcile itself.

        An earlier revision of this docstring claimed the boot check "catches it
        either way, one restart later" -- PANEL-FOUND, and NOT supported: boot
        runs at process start, so it says nothing about a gap opened mid-run
        until something restarts the daemon, which may be weeks.
        """
        if self._shadow_setting() != "on":
            # TWO panel rounds pulled this in opposite directions, and the
            # resolution is neither of their proposals.
            #
            # Round 1 (5/7): warning on EVERY shadow-off cycle is a
            # false-positive storm on dev/backtest hosts -- and retraining the
            # operator to ignore this warning is the exact failure that let the
            # soak's exit 2 go unread for four days.
            # Round 2 (6/7): but returning SILENTLY blinds the check to
            # "shadow was off while the accumulator advanced" -- which is the
            # leading candidate for THIS incident. That trades a false positive
            # for a false negative on the incident's own shape, which is worse.
            #
            # So: warn ONCE per process, and only when a realization actually
            # happened. A deliberately shadow-off host says it once at first
            # trade and is quiet thereafter; a daemon that lost the env var
            # still announces itself. Boot reconcile does NOT cover this on its
            # own -- it runs at process start, and a long-lived paper daemon can
            # go weeks between restarts.
            if self._ledger.realized_cents != self._realized_at_cycle_start and not (
                self._warned_shadow_off
            ):
                self._warned_shadow_off = True
                logger.warning(
                    "equities_value(%dd): realized moved %dc this cycle but "
                    "SIBYL_PAPER_LEDGER_SHADOW is not '1' — NOTHING is being "
                    "mirrored to the shadow log, so the ledger<->log gap widens "
                    "silently and the daily soak will report fold<checkpoint. "
                    "This is logged ONCE per process.",
                    self._ev.max_holding_days,
                    self._ledger.realized_cents - self._realized_at_cycle_start,
                )
            return
        expected = self._ledger.realized_cents - self._realized_at_cycle_start
        if expected == self._emitted_this_cycle and not self._unemitted_this_cycle:
            return
        logger.warning(
            "equities_value(%dd): ledger<->log DIVERGED this cycle (seq=%d) — "
            "realized moved %dc but only %dc was emitted to the shadow log "
            "(gap %dc). Unemitted: %s. Expect the soak's fold<checkpoint "
            "mismatch to widen by that amount until #1845's outbox lands.",
            self._ev.max_holding_days,
            self._ledger.cycle_seq,
            expected,
            self._emitted_this_cycle,
            expected - self._emitted_this_cycle,
            "; ".join(f"{t}={c}c ({w})" for t, c, w in self._unemitted_this_cycle)
            or "none recorded",
        )

    def _emit_realized(self, ticker: str, realized_cents: int, occurred: datetime) -> None:
        """BUFFER a residual 'adjustment' for this cycle's realized P&L.

        Shadow-only (gated on SIBYL_PAPER_LEDGER_SHADOW=1) and fail-soft -- the
        shadow leg must never break the rebalance.

        Buffered, not written (#1845). An earlier design wrote each event as it
        happened, which meant a cycle that later refused to save its checkpoint
        did NOT roll back cleanly: the emits that had already succeeded were
        COMMITTED, and the next cycle -- recomputing from fresh market data --
        might not reproduce those realizations at all. The log would then hold
        events the book never took: fold ABOVE checkpoint, which is strictly
        worse than the shortfall it replaced, because an over-count cannot be
        undone in an append-only log while a shortfall can be closed with a
        stamped correction (#2007).

        Buffering makes the cycle atomic on BOTH sides: one transaction for the
        whole batch (``_flush_emissions``), then the checkpoint. A crash or a
        refusal loses the buffer and the checkpoint together, which is the
        already-designed replay path.

        Idempotency key: ``adjustment|<ticker>|<cycle_seq>`` -- the persisted
        per-book cycle ordinal and NOTHING wall-clock, so a replay re-mints the
        same key and ``ON CONFLICT`` dedupes. See the key-history note in
        ``_flush_emissions``.
        """
        if self._shadow_setting() != "on":
            # The authoritative accumulator has already taken this realization,
            # so skipping opens a ledger<->log gap. Record it; the once-per
            # -process warning in _reconcile_cycle_emissions surfaces it.
            self._note_unemitted(ticker, realized_cents, "shadow_gate_off")
            return
        key = f"adjustment|{ticker}|{self._ledger.cycle_seq}"
        if key in self._keys_attempted_this_cycle:
            # Two realizations of one ticker in ONE cycle would mint one key and
            # the second would be silently dropped by ON CONFLICT. Detect it
            # here rather than discovering it as an unexplained shortfall.
            self._note_unemitted(ticker, realized_cents, "key_collision")
            return
        self._keys_attempted_this_cycle.add(key)
        self._pending_emissions.append((ticker, realized_cents, occurred, key))

    def _flush_emissions(self) -> None:
        """Write this cycle's buffered adjustments in ONE transaction.

        All land or none do. On failure nothing is in PG, so refusing to save
        the checkpoint (see ``_checkpoint_blocked_by_log_divergence``) leaves
        BOTH stores exactly where the last successful cycle left them.

        Key-history boundary: legacy deployed rows were keyed
        ``adjustment|<ticker>|<ISO-date>|<disc>`` (4 segments). The 3-segment
        shape can never equal a 4-segment key, so the keyspaces are disjoint.
        """
        if not self._pending_emissions:
            return
        try:
            from sibyl.learning.paper_ledger import (
                AppendOutcome,
                LedgerEvent,
                append_events_atomic,
            )

            outcome = append_events_atomic(
                [
                    LedgerEvent(
                        domain=self._ledger_domain,
                        account="paper",
                        event_type="adjustment",
                        contract_id=ticker,
                        side="",
                        quantity=0,
                        price_cents=0,
                        realized_pnl_cents=cents,
                        occurred_at=occurred,
                        idempotency_key=key,
                    )
                    for ticker, cents, occurred, key in self._pending_emissions
                ]
            )
            if outcome not in (AppendOutcome.INSERTED, AppendOutcome.DUPLICATE):
                # An explicit ALLOWLIST, not `is ERROR`. An earlier revision
                # tested for ERROR and let everything else fall through to
                # "emitted" -- reintroducing, in the batch path, exactly the
                # assume-success defect the panel found in the per-event one.
                # A future AppendOutcome member nobody has wired must block.
                why = (
                    "append_error"
                    if outcome is AppendOutcome.ERROR
                    else f"unknown_outcome:{outcome}"
                )
                for ticker, cents, _occurred, key in self._pending_emissions:
                    self._note_unemitted(ticker, cents, why)
                logger.warning(
                    "equities_value(%dd): shadow adjustment batch FAILED — NOTHING "
                    "was written (the transaction rolled back), so the checkpoint "
                    "will be refused and the cycle replayed. Keys: %s",
                    self._ev.max_holding_days,
                    ", ".join(k for *_x, k in self._pending_emissions),
                )
                return
            self._emitted_this_cycle += sum(c for _t, c, _o, _k in self._pending_emissions)
        except Exception:  # pragma: no cover — shadow path must never break trading
            # PANEL-FOUND: if a note raises here the `finally` below still clears
            # the buffer AND the exception escapes _flush_emissions, so the
            # end-of-cycle restore never runs and the mutated book survives --
            # the exact divergence this change exists to stop. Note defensively.
            for ticker, cents, _occurred, _key in self._pending_emissions:
                try:
                    self._note_unemitted(ticker, cents, "append_exception")
                except Exception:
                    self._emit_failed_this_cycle = True  # the part that must hold
            logger.warning(
                "equities_value(%dd): shadow adjustment batch raised — treating as "
                "unwritten; the checkpoint will be refused and the cycle replayed",
                self._ev.max_holding_days,
                exc_info=True,
            )
        finally:
            self._pending_emissions.clear()

    def _checkpoint_blocked_by_log_divergence(self) -> bool:
        """True when the shadow log refused a realization this cycle, so the
        checkpoint must NOT be saved.

        A method rather than an inline block so the guard can be exercised
        directly: a test that re-implements the log line proves nothing about
        what the cycle actually does.
        """
        if not self._emit_failed_this_cycle:
            self._consecutive_blocked_cycles = 0
            return False
        # #1845 -- the ONE change that actually stops the leak.
        #
        # The write order here was ALREADY the safe one: every realization
        # emits to PG (line ~654/~902) BEFORE the cycle's checkpoint save
        # below. So the panel's "invert the write order" was already
        # satisfied; the defect was purely that the emit was FAIL-SOFT, so
        # the checkpoint advanced past a log that had refused an event and
        # the two stores diverged permanently (an append-only log cannot be
        # back-filled with detail nobody kept -- #2007 could only be closed
        # with a lump correction).
        #
        # Refusing to save rolls the WHOLE cycle back: holdings, cash,
        # realized and cycle_seq all revert to the persisted state, so the
        # next cycle recomputes and re-emits under the SAME keys. That is
        # not a new code path -- it is exactly the crash-between-append-and
        # -save replay the idempotency contract was built for, and
        # ON CONFLICT dedupes the emits that did land.
        #
        # The book therefore skips a cycle rather than diverging. For a
        # paper book with no capital at risk that is the right trade.
        logger.critical(
            "equities_value(%dd): REFUSING to advance the checkpoint — %d "
            "realization(s) did not reach the shadow log this cycle (%s). "
            "The whole cycle is rolled back and will replay; the log and "
            "the book stay in step rather than diverging permanently.",
            self._ev.max_holding_days,
            len(self._unemitted_this_cycle),
            "; ".join(f"{t}={c}c ({w})" for t, c, w in self._unemitted_this_cycle),
        )
        # THE ACTUAL ROLLBACK. Without this the method only DELAYS the advance.
        if self._cycle_start_snapshot is not None:
            self._ledger = copy.deepcopy(self._cycle_start_snapshot)
        self._consecutive_blocked_cycles += 1
        if self._consecutive_blocked_cycles >= self.BLOCKED_CYCLES_BEFORE_WEDGED:
            # Liveness (panel, 5/7): a deterministic failure or a long PG outage
            # otherwise repeats the same CRITICAL forever, and "wedged" reads
            # identically to "idle" — the book simply stops producing NAV. Say
            # which one it is, with a count, so the two are distinguishable.
            logger.critical(
                "equities_value(%dd): WEDGED — %d consecutive cycles refused. The "
                "book has produced no NAV since the last good cycle and will not "
                "recover on its own if the failure is deterministic.",
                self._ev.max_holding_days,
                self._consecutive_blocked_cycles,
            )
        return True

    def _write_residual_snapshot(self) -> None:
        """Publish the ADR-013 residual snapshot the soak folds against:
        ``realized_pnl_cents`` only (NO cash_cents/day_start_equity_cents, so the
        soak classifies it residual and uses the realized-only fold). Atomic,
        fail-soft. This is the cohort book's soak key — the LiveTrader's frozen
        PnLTracker checkpoint is redirected off this path (see the cohort TOMLs)
        so there is exactly one writer."""
        path = self._residual_snapshot_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(f"{path}.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "realized_pnl_cents": self._ledger.realized_cents,
                        "max_holding_days": self._ev.max_holding_days,
                        "ts": datetime.now(UTC).isoformat(),
                        "source": "equities_value_residual",
                    },
                    indent=2,
                )
            )
            tmp.replace(path)
        except OSError:
            logger.debug("equities_value: residual snapshot write failed", exc_info=True)

    # ------------------------------------------------------------------ #
    #  Trading helpers                                                    #
    # ------------------------------------------------------------------ #

    def _cost(self, notional: float) -> float:
        return abs(notional) * (self._ev.round_trip_cost_bps / 10_000.0)

    def _realized_cents(self, shares: float, price: float, entry_price: float) -> int:
        """Realized P&L of closing ``shares`` at ``price`` in integer cents:
        proceeds net of the sell-side transaction cost, minus the lots' cost
        basis. Accumulated into ``_ledger.realized_cents`` and emitted verbatim
        so Σ(adjustments) == the residual snapshot exactly."""
        proceeds = shares * price
        return round(((proceeds - self._cost(proceeds)) - shares * entry_price) * 100)

    def _sell_all(self, ticker: str, price: float, occurred: datetime) -> None:
        lot = self._ledger.holdings.pop(ticker, None)
        if not lot:
            return
        shares = lot["shares"]
        proceeds = shares * price
        self._ledger.cash += proceeds - self._cost(proceeds)
        realized = self._realized_cents(shares, price, lot["entry_price"])
        self._ledger.realized_cents += realized
        self._emit_realized(ticker, realized, occurred)

    def _nav(self, marks: dict[str, float]) -> float:
        equity = self._ledger.cash
        for tkr, lot in self._ledger.holdings.items():
            equity += lot["shares"] * marks.get(tkr, lot["entry_price"])
        return equity

    @staticmethod
    def _age_days(entry_date: str, today: date) -> int:
        try:
            return (today - date.fromisoformat(entry_date)).days
        except (ValueError, TypeError):
            return 0

    # ------------------------------------------------------------------ #
    #  The once-per-cycle rebalance                                      #
    # ------------------------------------------------------------------ #

    def _try_cycle_lock(self) -> tuple[IO[str] | None, bool]:
        """Exclusive non-blocking flock guarding the cycle (Kimi M1, #1799
        panel round). Returns ``(handle, acquired)``.

        The lock lives on a SIDECAR ``<state_path>.lock`` file, not the ledger
        itself: ``_save_ledger`` replaces the ledger's inode (os.replace), so a
        flock taken on the ledger would silently stop excluding anyone who
        opens the file after the first save. The sidecar is never replaced.
        Held for the whole cycle, so the two-process overlap class (#41's root
        cause — two daemons replaying one cycle across a staggered restart) is
        excluded structurally, not just deduped after the fact. Books with no
        ``state_path`` are in-memory/test-only and skip locking.
        """
        path = self._ev.state_path
        if not path:
            return None, True
        lock_path = Path(f"{path}.lock")
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(lock_path, "a")
        except OSError:
            logger.warning(
                "equities_value(%dd): cannot open cycle lock %s — skipping cycle",
                self._ev.max_holding_days,
                lock_path,
                exc_info=True,
            )
            return None, False
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return None, False
        return fh, True

    async def generate_cycle_signals(self, positions=None, equity_cents=None):  # type: ignore[override]
        """Run one rebalance cycle, guarded fail-closed (#1799 panel round):

        * a book whose checkpoint exists but failed to parse REFUSES the cycle
          (see ``_load_ledger`` — trading it would mint colliding keys);
        * a second process contending for the same book skips the cycle with a
          WARNING instead of racing the read-modify-write (``_try_cycle_lock``).
        """
        if self._ledger_corrupt:
            logger.critical(
                "equities_value(%dd): REFUSING cycle — ledger %s is unreadable "
                "(fail-closed; repair or move the file and restart; trading a "
                "fresh book over it would mint colliding idempotency keys)",
                self._ev.max_holding_days,
                self._ev.state_path,
            )
            return []
        lock_fh, acquired = self._try_cycle_lock()
        if not acquired:
            logger.warning(
                "equities_value(%dd): another process holds the cycle lock on "
                "%s.lock — SKIPPING this cycle (two-process overlap, the #41 "
                "double-fire class, excluded structurally)",
                self._ev.max_holding_days,
                self._ev.state_path,
            )
            return []
        try:
            return await self._run_cycle()
        finally:
            if lock_fh is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()

    async def _run_cycle(self):
        from sibyl.domains.equities.value_portfolio import (
            ValuePortfolioBuilder,
            ValuePortfolioConfig,
            score_universe,
        )

        try:
            scored = score_universe(self._ev.model_dir, include_adrs=self._ev.include_adrs)
        except FileNotFoundError:
            logger.warning(
                "equities_value(%dd): model %s missing — skipping cycle (book untouched)",
                self._ev.max_holding_days,
                self._ev.model_dir,
            )
            return []

        marks = scored.latest_close
        if not scored.scores or not marks:
            # Data outage — do NOT liquidate the book on missing data.
            logger.warning(
                "equities_value(%dd): no scores/prices this cycle — book untouched",
                self._ev.max_holding_days,
            )
            return []

        occurred = datetime.now(UTC)  # recorded on events; NOT part of the dedup key
        today = occurred.date()
        # Advance the persisted cycle ordinal BEFORE any close so this cycle's
        # emissions carry their own idempotency discriminator (#1799). A crash
        # replay (or a staggered process, if it ever got past the flock) reloads
        # the same persisted seq → same keys → dedup (#41 preserved).
        # SELF-CAUGHT, and my own test was blind to it: this snapshot must be
        # taken BEFORE the seq bump. Taken after, the restore hands back the
        # ALREADY-INCREMENTED cycle_seq, so a refused cycle does not roll the
        # sequence back -- the replay then mints DIFFERENT keys and the whole
        # "same keys, ON CONFLICT dedupes" argument collapses.
        self._cycle_start_snapshot = copy.deepcopy(self._ledger)
        self._ledger.cycle_seq += 1
        # Ledger<->log reconciliation bookkeeping (#1845 observability half).
        # The authoritative side (`realized_cents`) is unconditional; the
        # mirroring side (`_emit_realized`) can silently not land FOUR ways --
        # the shadow env gate, an append ERROR, a blanket `except Exception`,
        # and ON CONFLICT dedup. Only the append-ERROR path warned, so a gap
        # that opened via the other three surfaced days later as an anonymous
        # `fold < checkpoint` soak mismatch with nothing naming the cycle or
        # the ticker. Capture both sides now; compare at end of cycle.
        self._realized_at_cycle_start = self._ledger.realized_cents
        self._emitted_this_cycle = 0
        self._unemitted_this_cycle = []
        # Cleared per cycle: keys are cycle-scoped, so a stale set would also
        # grow without bound in a long-lived process.
        self._keys_attempted_this_cycle = set()
        self._emit_failed_this_cycle = False
        self._pending_emissions = []
        # PANEL-FOUND (7/7, CRITICAL). Refusing to SAVE is not a rollback: this
        # is a long-lived daemon, so holdings, cash, realized_cents, cycle_seq
        # and nav_history all stay mutated in memory. The next cycle would then
        # start from that mutated state, increment cycle_seq AGAIN, and the
        # first clean cycle would quietly persist the failed cycle's trades --
        # reproducing the exact -5906c leak one cycle later, behind a log line
        # claiming the opposite. Snapshot the book so the refusal can actually
        # undo it.

        target = ValuePortfolioBuilder(
            ValuePortfolioConfig(
                n_positions=self._ev.top_n,
                min_piotroski_f=self._ev.min_piotroski,
                min_altman_z=self._ev.min_altman_z,
                max_sector_pct=self._ev.max_sector_pct,
            )
        ).build(
            scores=scored.scores,
            quality_data=scored.quality_data,
            sector_map=scored.sector_map,
        )
        target_weights = target.holdings  # ticker -> weight (Σ ≤ 1)

        # 1) Force-exit aged holdings, and any holding no longer in the target.
        exits = 0
        for ticker in list(self._ledger.holdings):
            lot = self._ledger.holdings[ticker]
            aged = self._age_days(lot.get("entry_date", ""), today) >= self._ev.max_holding_days
            if aged or ticker not in target_weights:
                price = marks.get(ticker, lot["entry_price"])
                self._sell_all(ticker, price, occurred)
                exits += 1

        # 2) Rebalance to target dollar allocations on the post-exit NAV.
        nav = self._nav(marks)
        buys = sells = 0
        for ticker, weight in target_weights.items():
            price = marks.get(ticker)
            if not price or price <= 0:
                continue  # can't price → leave alone
            target_dollars = nav * weight
            lot = self._ledger.holdings.get(ticker)
            cur_shares = lot["shares"] if lot else 0.0
            target_shares = math.floor(target_dollars / price)
            delta = target_shares - cur_shares
            if delta == 0:
                continue
            notional = delta * price
            if delta > 0:
                if notional + self._cost(notional) > self._ledger.cash:
                    # not enough cash (cost/rounding) — buy what we can afford
                    affordable = math.floor(
                        self._ledger.cash / (price * (1 + self._ev.round_trip_cost_bps / 10_000.0))
                    )
                    delta = max(0, affordable - 0)
                    if delta <= 0:
                        continue
                    notional = delta * price
                buy_cost = self._cost(notional)
                self._ledger.cash -= notional + buy_cost
                # Record a COST-INCLUSIVE entry basis (#41 follow-up): the buy-side
                # transaction cost is paid from cash here, so it must enter the
                # lot's basis — otherwise realized P&L (proceeds − sell_cost −
                # shares·entry) omits it and OVERSTATES the cash-true PnL by the
                # cumulative buy-side cost. Baking it into entry_price makes
                # realized == the net cash delta (both legs' costs netted).
                if lot:
                    # weighted-average entry; reset clock on net adds is avoided —
                    # keep original entry_date so the holding still ages out.
                    total = cur_shares + delta
                    lot["entry_price"] = (
                        cur_shares * lot["entry_price"] + notional + buy_cost
                    ) / total
                    lot["shares"] = total
                else:
                    self._ledger.holdings[ticker] = {
                        "shares": float(delta),
                        "entry_price": (notional + buy_cost) / delta,
                        "entry_date": today.isoformat(),
                    }
                buys += 1
            else:  # trim
                self._sell_partial(ticker, -delta, price, occurred)
                sells += 1

        # 3) Record NAV and persist.
        nav_after = self._nav(marks)
        self._ledger.nav_history.append(
            {
                "date": today.isoformat(),
                "ts": datetime.now(UTC).isoformat(),
                "nav": round(nav_after, 2),
                "cash": round(self._ledger.cash, 2),
                "n_holdings": len(self._ledger.holdings),
            }
        )
        self._flush_emissions()
        self._reconcile_cycle_emissions()
        if self._checkpoint_blocked_by_log_divergence():
            return []
        self._save_ledger()
        self._write_residual_snapshot()  # ADR-013 soak key (realized-only residual)
        logger.info(
            "equities_value(%dd): NAV=$%.2f cash=$%.2f holdings=%d (exits=%d buys=%d trims=%d)",
            self._ev.max_holding_days,
            nav_after,
            self._ledger.cash,
            len(self._ledger.holdings),
            exits,
            buys,
            sells,
        )
        return []  # headless — all trading happens in the internal ledger

    def _sell_partial(self, ticker: str, shares: float, price: float, occurred: datetime) -> None:
        lot = self._ledger.holdings.get(ticker)
        if not lot:
            return
        shares = min(shares, lot["shares"])
        proceeds = shares * price
        self._ledger.cash += proceeds - self._cost(proceeds)
        realized = self._realized_cents(shares, price, lot["entry_price"])
        self._ledger.realized_cents += realized
        self._emit_realized(ticker, realized, occurred)
        lot["shares"] -= shares
        if lot["shares"] <= 1e-9:
            self._ledger.holdings.pop(ticker, None)
