"""Alpha event ledger — the ADR-021 Phase-1 provenance + measurement keystone.

Two-phase, PG-backed write that finally ties a *settlement* back to the
(``model_id``, ``model_version``) that produced the *prediction* — the root
gap ADR-021 fixes (``SettlementEvent`` carries no model identity, and
``PerModelTracker`` buckets by domain not model, so per-(model, version)
rolling IC is structurally impossible today).

Phase 1 (``record_prediction``)
    One immutable row per prediction, minted at decision time — *including*
    gate-rejected / unfilled WATCH/HOLD names, because we measure the **model**
    not the executor and 99% of scored names never fill. Provenance
    (``prediction_id``, ``feature_set_id``, ``model_id`` / ``model_version`` /
    ``model_dir`` / ``regime_id`` / ``challenger_name``) is minted/stamped onto
    ``Signal.metadata`` by the caller (see ``mint_signal_provenance``) and read
    back off the signal here.

Phase 2 (``mark_settled``)
    Back-fill the open row on resolve, matched by ``prediction_id`` (preferred)
    or the natural key. Computes ``realized_pnl_cents = gross - cost`` and
    ``time_to_resolution_hours``.

Correctness invariants (ADR-021 §5)
-----------------------------------
* **Replay double-count.** PgEventBus replays the last 24h on every restart +
  NOTIFY-fans cross-process, so ``mark_settled`` dedups on
  ``(contract_id, settled_at)`` via :meth:`_settlement_key` (copied verbatim
  from ``PerModelTracker._settlement_key``). The ``UNIQUE`` natural key on the
  table is the DB-level backstop. This is the exact mechanism behind the prior
  11x economics double-count.
* **Backtest pollution.** ``walk_forward_live`` publishes through the same bus;
  ``mark_settled`` drops events flagged ``is_backtest`` so synthetic
  settlements never enter the production scoreboard. ``record_prediction``
  *tags* (does not drop) ``is_backtest`` so paper/backtest cohorts can be
  partitioned later without rebuilding (ADR-021 §5).
* **Gross vs net.** ``realized_pnl_cents`` on a ``SettlementEvent`` is GROSS
  (the crypto +78% incident was zero-fee accounting). ``cost_cents`` must come
  from the venue CostModel/TCA at join time; when unknown it is left NULL — a
  NULL is the explicit "un-costed / gross" flag, never trust gross as net.
  Until 2026-08 that requirement had NO implementation anywhere (audit
  2026-08-01): every settled row carried NULL, so ``realized == gross`` on ~1.1M
  rows and the derived "realized = gross − cost" check could not fail.
  :func:`kalshi_fee_cents` + :meth:`AlphaEventLedger._derive_cost_cents` are the
  producer — Kalshi's deterministic ``ceil(0.07·C·P·(1−P))`` taker fee, derived
  ONLY when a filled ``quantity``, a Kalshi domain and a real 1–99¢ entry price
  are all present. **Historical rows keep their NULL forever**; back-filling a
  computed fee would invent a charge the venue never made.
  ``monitoring/measurement_health``'s ``cost_accounting`` check reports that
  un-costed history as "the invariant could not run", never as a pass.
* **Fail-soft.** Every DB op is best-effort and logged; a ledger write failure
  must never break the trade / settle path.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from sibyl.learning.prob_convention import (
    KNOWN_BASES,
    PROB_CONVENTION_BASIS_KEY,
    PROB_CONVENTION_KEY,
    ProbConvention,
)
from sibyl.reality.determination_store import INHERITED_SETTLE_REASONS

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sibyl.learning.settlement_bus import SettlementEvent
    from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)

# ADR-021 #24 tripwire (never-silent guard): counts predictions recorded via the
# ``signal.model_prob`` fallback on a side='no' signal with NO ``forecast_prob``
# stamp. By the Signal contract that fallback records the SIDE-RELATIVE
# bet-confidence as the P(YES) forecast — the exact bug that corrupted every crypto
# signal_ensemble row (Brier(p)=0.73-0.83 vs Brier(1-p)=0.15-0.19 on side='no'). A
# producer that breaks the contract records whatever it put in model_prob instead:
# directional's exits carried P(YES) until #2165 (b), so their rows were right by
# accident and the warning named the wrong space. Either way the row's convention is
# unproven. Module-level so ops/tests can read it; WARNING once per process per
# model_id, then debug.
SIDE_RELATIVE_NO_FALLBACKS = 0
_side_relative_warned_models: set[str] = set()


def _note_side_relative_no_fallback(model_id: str, contract_id: str) -> None:
    global SIDE_RELATIVE_NO_FALLBACKS
    SIDE_RELATIVE_NO_FALLBACKS += 1
    log = logger.debug if model_id in _side_relative_warned_models else logger.warning
    _side_relative_warned_models.add(model_id)
    log(
        "AlphaEventLedger: side='no' prediction %s (model %s) carries NO "
        "forecast_prob stamp — recording model_prob as predicted_prob, which the "
        "Signal contract makes side-relative (P(bet side), NOT P(YES)); a producer "
        "that breaks the contract records its own convention. Either way this row's "
        "convention is unproven until the emitting strategy stamps forecast_prob "
        "(ADR-021 #24; fallback_count=%d)",
        contract_id,
        model_id,
        SIDE_RELATIVE_NO_FALLBACKS,
    )


# Migration 071 tripwire: counts DECLARATIONS the writer refused. A refusal is a producer
# bug: a label outside the vocabulary, a non-default label with no basis, or 'p_yes'
# without the forecast_prob it describes. The row still lands, as 'unknown', because
# the DB's CHECK would otherwise reject the INSERT and lose it. An UNDECLARED row is the
# normal fail-closed case and is not counted. WARNING once per (model_id, reason) per
# process, then debug.
PROB_CONVENTION_REFUSALS = 0
_prob_convention_warned: set[tuple[str, str]] = set()


def _refuse_prob_convention(model_id: str, contract_id: str, reason: str, declared: Any) -> None:
    global PROB_CONVENTION_REFUSALS
    PROB_CONVENTION_REFUSALS += 1
    key = (model_id, reason)
    log = logger.debug if key in _prob_convention_warned else logger.warning
    _prob_convention_warned.add(key)
    log(
        "AlphaEventLedger: refusing prob_convention declaration %r on %s (model %s): %s. "
        "Recording 'unknown' (refusal_count=%d)",
        declared,
        contract_id,
        model_id,
        reason,
        PROB_CONVENTION_REFUSALS,
    )


def _resolve_prob_convention(
    meta: dict[str, Any], *, model_id: str, contract_id: str
) -> tuple[str, str | None]:
    """``(prob_convention, prob_convention_basis)`` for one row, from the declaration.

    A label is only ever the producer's DECLARATION. The presence of ``forecast_prob``
    is not one: economics and MLB stamp a ``forecast_prob`` that is P(YES) of a
    different event (MEASUREMENT_TABLE.md; #2315). Anything short of a well-formed
    declaration records ``'unknown'``, the value a scoring consumer refuses.

    An explicit ``'unknown'`` declaration records ``('unknown', None)`` even when a basis
    is declared: a basis explains a non-default label, and ``'unknown'`` needs none. The
    checks run in a fixed order, and a refusal's reason names the FIRST failure:
    vocabulary, then the registry (``KNOWN_BASES``: is this basis registered for THIS
    label), then ``p_yes`` requires the ``forecast_prob`` it describes.
    """
    unknown = (ProbConvention.UNKNOWN.value, None)
    declared = meta.get(PROB_CONVENTION_KEY)
    if declared is None:
        return unknown
    try:
        convention = ProbConvention(declared) if isinstance(declared, str) else None
    except ValueError:
        convention = None
    if convention is None:
        _refuse_prob_convention(model_id, contract_id, "not in the vocabulary", declared)
        return unknown
    if convention is ProbConvention.UNKNOWN:
        return unknown
    basis = meta.get(PROB_CONVENTION_BASIS_KEY)
    if not isinstance(basis, str) or KNOWN_BASES.get(basis) is not convention:
        # The registry, not the producer, decides what may vouch for a label: an
        # unregistered basis (an untraced attestation name, a typo, a blank) or a basis
        # registered for a DIFFERENT label is refused (#2330 round 1).
        _refuse_prob_convention(
            model_id, contract_id, f"basis {basis!r} is not registered for this label", declared
        )
        return unknown
    if convention is ProbConvention.P_YES and "forecast_prob" not in meta:
        # predicted_prob fell back to model_prob, the TRADED-side confidence; a p_yes
        # label would describe a value that was not recorded.
        _refuse_prob_convention(model_id, contract_id, "p_yes without forecast_prob", declared)
        return unknown
    return convention.value, basis


# ── Venue cost rule (Kalshi) ───────────────────────────────────────────────
#
# ``settle_reason`` values meaning "settled but NEVER TRADED": the forecast sweep
# (:meth:`AlphaEventLedger.mark_settled_forecasts`, default ``'forecast'``) and the
# M5 settlement reconciler's cache/API back-fills
# (``learning/settlement_reconciler.SETTLE_REASON_{CACHE,API}``). All three zero
# gross/realized and write ``cost_cents=NULL`` because there was NO position —
# hence no fee, and a NULL cost on such a row is CORRECT, not a measurement gap.
# Read by the cost producer below (never derive a fee for an untraded row) and by
# ``monitoring/measurement_health`` (never amber a forecast-only cohort for a fee
# it did not incur). Single source of truth for both; drift-locked by test.
FORECAST_SETTLE_REASONS: frozenset[str] = frozenset(
    {"forecast", "reconciler_cache", "reconciler_api"}
)

# The settle reasons that mean "copied from the venue", rendered for SQL from their one
# definition. Sorted: a frozenset's string order varies per process, the SQL text should not.
_VENUE_REASONS_SQL = ", ".join(f"'{r}'" for r in sorted(INHERITED_SETTLE_REASONS))

# A settled row a genuine POSITION settle may upgrade (#2353): the settle sweep's own
# observe-only write. The sweep settles as 'forecast' and, since #2313, weather's as the
# venue's reason; it always writes gross 0 and cost NULL. A position settle writes the
# executed gross (and, when its fills are known, a cost), so a row a first book's
# position already settled is never re-upgraded by a second book. 'reconciler_*'
# back-fills stay out, as before. One fragment, so the SQL and its test double agree.
_SWEEP_SETTLED_UPGRADEABLE = (
    f"(settle_reason IN ('forecast', {_VENUE_REASONS_SQL}) "
    "AND gross_pnl_cents = 0 AND cost_cents IS NULL)"
)

# The settle write, shared by both UPDATEs so they cannot drift (#2353 round 1).
# - settle_reason: THIS settle's reason. A settle that names none (the position path of
#   every domain but weather) keeps a VENUE label on a row it upgrades, because the
#   verdict there is still the venue's, and writes NULL over anything else, as before: an
#   executed row must never keep 'forecast', the "never traded, no fee" label.
# - realized_value: THIS settle's scalar. One that carries none keeps the scalar the
#   sweep already recorded (the observed truth) rather than erasing it.
_SETTLE_SET = (
    "outcome=%s, settled_price_cents=%s, gross_pnl_cents=%s, "
    "cost_cents=%s, realized_pnl_cents=%s, settled_at=%s, "
    f"settle_reason=COALESCE(%s, CASE WHEN settle_reason IN ({_VENUE_REASONS_SQL}) "
    "THEN settle_reason END), "
    "time_to_resolution_hours=%s, realized_value=COALESCE(%s, realized_value) "
)

# Domains routed to Kalshi, i.e. the ones whose ledger rows a Kalshi fee may
# legitimately be derived for. Kept in sync with ``live_trader._LEDGER_DOMAINS``
# (imported as a literal rather than by reference — ``live_trader`` imports THIS
# module, so the reverse import would cycle). Fail-CLOSED: a domain not listed
# here never gets a derived cost, because Kalshi's schedule is not a general
# multi-venue cost model and charging it to an equities/futures settle would be a
# fabricated fee. Kalshi is the only live-capital venue (ADR-027).
KALSHI_FEE_DOMAINS: frozenset[str] = frozenset(
    {"nfl", "mlb", "nhl", "crypto", "weather", "economics"}
)

# Kalshi's variable trading fee, as an exact rational: fee = 0.07 · C · P · (1−P)
# where P is the price in DOLLARS and C the contract count, **rounded UP** and
# charged ONCE on the order aggregate. Sources in-repo:
# ``docs/adr/027-satellite-mandate-alpha-over-preservation.md`` — "Kalshi's fee is
# approximately ``0.07 × P × (1−P)``, rounded up. On a 50¢ contract that is ~2¢…
# On a 5–10¢ contract it is ~1¢ — 10–20% of premium" — and again in the same ADR's
# D1 experiment spec ("with Kalshi's ``0.07·P·(1−P)`` rounded up").
_KALSHI_FEE_NUMERATOR = 7  # 0.07 × 100 (P and the result are both in CENTS)
_KALSHI_FEE_DENOMINATOR = 10_000  # 100 (rate) × 100 (P) — see the derivation below


def kalshi_fee_cents(price_cents: int, n_contracts: int) -> int:
    """Kalshi's taker fee for ONE order aggregate, in integer cents.

    ``fee = ceil(0.07 · C · P · (1−P) · 100)`` with ``P = price_cents / 100``,
    which in exact integer arithmetic is::

        ceil(7 · C · price_cents · (100 − price_cents) / 10_000)

    Two things this gets right that a naive implementation does not:

    * **Ceil, not round.** ``KalshiCostModel.fee_cents``
      (``execution/trade_executor.py``) does ``round()`` per contract, so it
      models a fee of EXACTLY ZERO at ``price_cents <= 7`` or ``>= 93``
      (``round(0.4557) == 0``) — precisely the cheap-tail band ADR-027 identifies
      as the most heavily taxed (10–20% of premium). A zero there makes a
      marginal cheap-tail trade look profitable when the venue's own fee kills it.
    * **Ceil ONCE, on the aggregate.** Ceiling per contract and multiplying
      over-charges by up to ~2.2x in the tails (100 contracts at 7¢ is 46¢, not
      100¢).

    Integer arithmetic throughout, so no float artifact can push an exact value
    over an integer boundary. Fail-closed to ``0`` for a degenerate price
    (``<= 0`` or ``>= 100``: no variance term) or a non-positive quantity.

    SCOPE — this models the **taker** fee on **one side**. Kalshi charges no
    settlement fee, so for a position held to expiry (what a ``SettlementEvent``
    represents) the entry taker fee is the whole cost. A position closed by
    TRADING out incurs a second fee this does not see, and a maker fill would be
    cheaper — so a caller with real TCA data should pass its measured cost
    instead. Over-, never under-counting is the conservative direction for a
    promotion gate (the same argument ``cost_model_for_exchange`` makes).
    """
    if n_contracts <= 0 or price_cents <= 0 or price_cents >= 100:
        return 0
    numerator = _KALSHI_FEE_NUMERATOR * n_contracts * price_cents * (100 - price_cents)
    # Integer ceiling division (numerator and denominator are both positive).
    return -(-numerator // _KALSHI_FEE_DENOMINATOR)


class _DbLike(Protocol):
    """The slice of ``SibylDatabase`` the ledger needs (lets tests inject a fake)."""

    def execute(self, query: str, params: tuple[Any, ...] | None = ...) -> None: ...

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> tuple[Any, ...] | None: ...

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...


# SQL for the crash-durable identity recovery (see ``lookup_open_identity``):
# the most-recent OPEN (unsettled) ledger row for a contract, of THE CALLER'S OWN
# model. Two books can hold open rows on one contract; without the model filter a
# book that minted nothing borrowed another book's row and wrote its P&L onto that
# book's prediction (#2357). Ordered newest-first so a re-opened contract recovers
# the live prediction, not a stale one.
_OPEN_IDENTITY_SELECT = (
    "SELECT prediction_id, model_id, model_version, regime_id "
    "FROM alpha_event_ledger "
    "WHERE contract_id = %s AND model_id = %s AND settled_at IS NULL "
    "ORDER BY predicted_at DESC LIMIT 1"
)

# ADR-021 #52-weather: all OPEN (unsettled, non-backtest) forecast rows for a
# (model, version, domain) — the pre-gate predictions still awaiting an outcome, so the
# forecast-settlement sweep knows which contracts to resolve. ASC by predicted_at so the
# caller keeps the EARLIEST row per contract (matches the scoreboard's decision-time
# dedup: settling that row marks the scored leg complete).
_OPEN_FORECAST_SELECT = (
    "SELECT contract_id, prediction_id, model_id, model_version, regime_id, "
    "predicted_at, predicted_prob, event_ticker "
    "FROM alpha_event_ledger "
    "WHERE model_id = %s AND model_version = %s AND domain = %s "
    "AND settled_at IS NULL AND COALESCE(is_backtest, FALSE) = FALSE "
    "ORDER BY predicted_at ASC"
)

# Page size for the domain-scoped sweep select's cursor pagination (see
# ``open_forecast_rows_for_domain``). Exposed so the sweep caller
# (live_trader._sweep_forecast_domain) can detect a FULL final page that settled 0 —
# the head-of-line starvation signature — without hardcoding a second constant.
OPEN_FORECAST_DEFAULT_LIMIT = 500

# Domain-scoped variant (panel-approved reconciler re-key, 2026-07-01): ALL models'
# open forecast rows for a domain, so the sweep settles each row by its OWN ledger
# identity instead of a config-derived model_id (which starved nhl — filesystem-pinned
# config → '' → silent skip — and can never cover challenger/cohort books). Rows with
# empty identity are excluded HERE (they cannot be settled per-model downstream and
# would surface as unattributable measurement noise). ``LIMIT`` bounds ONE PAGE;
# ``open_forecast_rows_for_domain`` loops this query to fetch every page (task #4,
# P1b) — a single fixed-LIMIT SELECT silently truncated once one crypto event's
# ~188-bracket full-ladder recording × N concurrent events × 2 identities
# (production + shadow) routinely exceeded the old 500-row cap, and the un-returned
# brackets could never settle (a scalar-bracket partition never completes → the
# scorer drops the whole event).
#
# Head-of-line starvation fix (panel-approved 2026-07-02): the per-(contract, model,
# version) dedup is pushed DOWN to SQL — the inner ``DISTINCT ON`` (the #1135 /
# task-#55 scoreboard precedent) keeps the EARLIEST ``predicted_at`` row per identity
# IN POSTGRES, so ``LIMIT`` bounds *identities*, not raw rows. Before this the LIMIT
# applied to raw rows ordered by ``predicted_at ASC``: a block of ancient,
# permanently-unresolvable rows (3.7k legacy economics rows on gmk) pinned the window
# forever and everything younger starved. The outer query re-imposes the chronological
# ``predicted_at`` order the caller documents (oldest identities settle first), with
# ``prediction_id`` (globally unique — the table's PK) as a tie-breaker so ties on
# ``predicted_at`` sort deterministically — required for the cursor pagination below
# to be stable (a non-deterministic order among ties could skip or repeat a row across
# pages).
_OPEN_FORECAST_DOMAIN_SELECT = (
    "SELECT contract_id, prediction_id, model_id, model_version, regime_id, "
    "predicted_at, predicted_prob, event_ticker FROM ("
    "SELECT DISTINCT ON (contract_id, model_id, model_version) "
    "contract_id, prediction_id, model_id, model_version, regime_id, "
    "predicted_at, predicted_prob, event_ticker "
    "FROM alpha_event_ledger "
    "WHERE domain = %s "
    "AND settled_at IS NULL AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND model_id IS NOT NULL AND model_id <> '' AND model_version IS NOT NULL "
    "ORDER BY contract_id, model_id, model_version, predicted_at ASC"
    ") d ORDER BY predicted_at ASC, prediction_id ASC "
    "LIMIT %s"
)

# Pagination continuation (task #4, P1b): the SAME identity-deduped set as
# ``_OPEN_FORECAST_DOMAIN_SELECT`` above, but resumes strictly AFTER the caller's
# last-seen cursor ``(predicted_at, prediction_id)`` — the stable 2-column key the
# outer ``ORDER BY`` sorts on. Used by ``open_forecast_rows_for_domain`` for every
# page after the first; the loop stops on a short page (< the page size), so the
# accumulated result is ALWAYS the complete open set, never a truncated window.
_OPEN_FORECAST_DOMAIN_SELECT_PAGE = (
    "SELECT contract_id, prediction_id, model_id, model_version, regime_id, "
    "predicted_at, predicted_prob, event_ticker FROM ("
    "SELECT DISTINCT ON (contract_id, model_id, model_version) "
    "contract_id, prediction_id, model_id, model_version, regime_id, "
    "predicted_at, predicted_prob, event_ticker "
    "FROM alpha_event_ledger "
    "WHERE domain = %s "
    "AND settled_at IS NULL AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND model_id IS NOT NULL AND model_id <> '' AND model_version IS NOT NULL "
    "ORDER BY contract_id, model_id, model_version, predicted_at ASC"
    ") d WHERE (predicted_at, prediction_id) > (%s, %s) "
    "ORDER BY predicted_at ASC, prediction_id ASC "
    "LIMIT %s"
)

# Defensive cap on pagination pages (never expected to bind — ``prediction_id`` is
# the table's globally-unique PK, so a correct DB strictly advances the cursor every
# page). Guards against a hang (rather than a mere truncation) if a DB implementation
# ever violates that invariant; logged loudly, never a silent infinite loop.
_OPEN_FORECAST_MAX_PAGES = 2000


# ── Provenance mint ────────────────────────────────────────────────────────


def feature_set_id(model_dir: Path | str | None) -> str | None:
    """Deterministic sha256 over the ordered ``feature_schema.json`` feature names.

    Stable per ``model_dir`` (the schema is frozen alongside the trained model),
    so the same model always mints the same id and a feature-set change is a new
    id. Returns ``None`` when no schema is on disk (model trained before the
    schema artifact, or ``model_dir`` unknown) — callers carry NULL.
    """
    if model_dir is None:
        return None
    try:
        from sibyl.models.feature_schema import read_feature_schema

        schema = read_feature_schema(model_dir)
        if schema is None:
            return None
        names = schema.feature_names()
    except Exception:
        logger.debug("feature_set_id mint failed for %s", model_dir, exc_info=True)
        return None
    if not names:
        return None
    # Ordered names, NUL-joined so reordering / name collisions can't alias.
    digest = hashlib.sha256("\x00".join(names).encode("utf-8")).hexdigest()
    return digest


#: ``Signal.metadata`` flag: "no market quote existed for this contract".
#:
#: Set by any synthesizer that fabricates a value for the non-optional
#: ``Signal.price_cents``. The ledger honours it by declining the price_cents
#: fallback, so the measurement column records NULL rather than the sentinel.
#: A POSITIVE marker on purpose — a discriminator that must be opted into cannot
#: silently miss a synthesizer nobody remembered to enumerate.
MARKET_PRICE_UNKNOWN_KEY = "market_price_unknown"


def mint_signal_provenance(
    signal: Signal,
    *,
    model_id: str,
    model_version: int | None,
    model_dir: Path | str | None = None,
    regime_id: str | None = None,
    challenger_name: str | None = None,
) -> str:
    """Mint + stamp the provenance spine onto ``Signal.metadata`` (ADR-021 §1b).

    Mints ``prediction_id`` (uuid4 — durable PK; ``trace_id`` is ephemeral and
    48-bit) and ``feature_set_id`` (sha256 of the model's feature schema), then
    stamps ``model_id`` / ``model_version`` / ``model_dir`` / ``feature_set_id``
    / ``regime_id`` / ``challenger_name`` into ``signal.metadata`` so they ride
    the existing JSONL-context dict to settlement. Returns the ``prediction_id``.

    Idempotent on re-stamp: a signal that already carries a ``prediction_id``
    keeps it (so a re-scored-then-recorded name is one prediction, not two).
    """
    meta = signal.metadata if signal.metadata else {}
    prediction_id = meta.get("prediction_id") or uuid.uuid4().hex
    meta["prediction_id"] = prediction_id
    meta["model_id"] = model_id
    meta["model_version"] = model_version
    if model_dir is not None:
        meta["model_dir"] = str(model_dir)
    fsid = meta.get("feature_set_id") or feature_set_id(model_dir)
    if fsid is not None:
        meta["feature_set_id"] = fsid
    if regime_id is not None:
        meta["regime_id"] = regime_id
    if challenger_name is not None:
        meta["challenger_name"] = challenger_name
    signal.metadata = meta
    return prediction_id


# ── Ledger ─────────────────────────────────────────────────────────────────


def _ledger_edge_cents(signal: Any, meta: dict[str, Any]) -> int | None:
    """``signal.edge_cents``, or None when there was no market to have an edge on.

    Same argument as ``LiveTrader._ledger_market_price_cents``, one column over,
    and missed on the first pass. When no quote exists the ladder synthesizers
    compute ``edge_cents = model_prob_cents - 50``: an edge measured against a
    FABRICATED market. ``market_price_cents`` correctly goes NULL for those rows,
    so the fabrication was invisible in the column everyone watches while sitting
    in plain sight in the one beside it — a plausible integer, in range, derived
    from the exact sentinel 1.03M rows were quarantined for.

    ENFORCED HERE, not at the call site, because the two writers do not share one.
    ``LiveTrader._record_crypto_full_ladders`` goes through
    ``_record_alpha_prediction``; ``ShadowForecaster.record_event_ladder`` calls
    ``record_prediction`` DIRECTLY. A live_trader-side mapper would have fixed
    exactly half of a paired comparison — the specific failure this whole arc keeps
    producing. The ledger owns ``MARKET_PRICE_UNKNOWN_KEY``, so it is where the
    rule is unavoidable.

    ``Signal.edge_cents`` itself is untouched: it is what the synthesizer used to
    pick a side, and the side IS recorded. Only the measurement surface goes NULL,
    because "no edge computable" is the true statement about it.
    """
    if meta.get(MARKET_PRICE_UNKNOWN_KEY):
        return None
    edge = getattr(signal, "edge_cents", None)
    return int(edge) if edge is not None else None


class AlphaEventLedger:
    """Two-phase, PG-backed alpha event ledger (ADR-021 P1-1).

    Best-effort by construction: a ``None`` / unavailable DB or any write
    failure degrades to a logged no-op so the trade and settle paths are never
    blocked. ``db`` defaults to the shared ``SibylDatabase`` pool; tests inject
    a fake implementing :class:`_DbLike`.
    """

    _INSERT_COLUMNS = (
        "prediction_id",
        "trace_id",
        "model_id",
        "model_version",
        "model_dir",
        "challenger_name",
        "feature_set_id",
        "domain",
        "strategy",
        "regime_id",
        "contract_id",
        "event_ticker",
        "predicted_prob",
        "predicted_rank",
        "market_price_cents",
        "quote_bid_cents",
        "quote_ask_cents",
        "quote_observed_at",
        "edge_cents",
        "side",
        "side_known",
        "predicted_at",
        "horizon_bucket",
        "strike_type",
        "floor_strike",
        "cap_strike",
        "is_backtest",
        "record_only",
        # Migration 071: WHICH EVENT predicted_prob is a probability of, and why the row
        # says so. Resolved from the producer's declaration by
        # `_resolve_prob_convention`; never inferred from forecast_prob.
        "prob_convention",
        "prob_convention_basis",
    )

    def __init__(self, db: _DbLike | None = None) -> None:
        self._db_explicit = db
        # Seen-set of settlement identities already folded in this process —
        # fast-path guard mirroring PerModelTracker. The DB UNIQUE + the
        # open-row-UPDATE idempotency are the durable cross-restart backstop.
        self._seen: set[str] = set()
        # Ledger-health counters (panel review): a measurement instrument must
        # NEVER lose data silently. PR-2's scoreboard surfaces these so a skipped
        # prediction or an unmatched settlement is visible, not invisible.
        self.skipped_missing_identity = 0  # predictions dropped: no model_id/version
        # Genuine misses: settlements that carry an identity (a prediction_id or a
        # model_id) and still found no open prediction row.
        self.unmatched_settlements = 0
        # Settlements that carry NO identity at all (no prediction_id, no model_id):
        # the settling book has no ledger identity, so there is no row it could
        # match, by design (#2357). Counted apart so a genuine miss stays visible in
        # the one above.
        self.unmatched_no_identity = 0

    @property
    def _db(self) -> _DbLike | None:
        if self._db_explicit is not None:
            return self._db_explicit
        try:
            from sibyl.db import get_db

            return get_db()
        except Exception:
            logger.debug("AlphaEventLedger: no DB available", exc_info=True)
            return None

    @staticmethod
    def _settlement_key(event: SettlementEvent) -> str:
        """Stable identity for a settlement: prediction + contract + settle time.

        Extends ``PerModelTracker._settlement_key`` (the dedup key PgEventBus's
        docstring tells counting subscribers to use) with ``prediction_id``:
        two models can settle the SAME contract at the SAME time (each its own
        ledger row), so the bare ``contract|settled_at`` key would falsely drop
        the second (panel review). ``settled_at`` is isoformatted so the key
        round-trips through JSON persistence unchanged.
        """
        settled = getattr(event, "settled_at", None)
        settled_s = settled.isoformat() if settled is not None else ""
        pid = getattr(event, "prediction_id", None) or ""
        return f"{pid}|{event.contract_id}|{settled_s}"

    # -- Crash-durable identity recovery --------------------------------------

    def lookup_open_identity(self, contract_id: str, *, model_id: str) -> dict[str, Any] | None:
        """Recover a prediction's model identity from the durable PG open row.

        The settlement→prediction join normally rides ``LiveTrader``'s in-memory
        ``_signal_registry`` (persisted only on graceful ``on_stop``, NOT in the
        periodic checkpoint). After an UNGRACEFUL restart (crash / OOM / SIGKILL
        / watchdog) every prediction recorded since the last graceful stop is
        gone from that registry, so at settlement ``model_version`` is ``None``
        and BOTH the ledger back-fill and the scoreboard silently drop the event.

        This method recovers the identity that was persisted crash-durably to
        Postgres at ``record_prediction`` time: the most-recent OPEN (unsettled)
        ledger row for ``contract_id`` OF ``model_id``, the caller's own model.
        ``model_id`` is required and has no default: "any model" is how a book that
        minted nothing borrowed another book's row (#2357). A falsy ``model_id``
        returns ``None`` without querying. Returns the provenance dict
        (``prediction_id`` / ``model_id`` / ``model_version`` / ``regime_id``) or
        ``None`` when there is no DB, no open row, or any error (fail-soft — a DB
        outage must never break the settle path).
        """
        if not model_id:
            return None
        db = self._db
        if db is None:
            return None
        try:
            rows = db.fetch_all_dicts(_OPEN_IDENTITY_SELECT, (contract_id, model_id))
        except Exception:
            logger.debug(
                "AlphaEventLedger.lookup_open_identity failed for %s",
                contract_id,
                exc_info=True,
            )
            return None
        if not rows:
            return None
        row = rows[0]
        return {
            "prediction_id": row.get("prediction_id"),
            "model_id": row.get("model_id"),
            "model_version": row.get("model_version"),
            "regime_id": row.get("regime_id"),
        }

    def open_forecast_contracts(
        self, model_id: str, model_version: int, domain: str
    ) -> list[dict[str, Any]]:
        """Open (unsettled, non-backtest) forecast rows for (model, version, domain).

        ADR-021 #52-weather: the pre-gate predictions still awaiting an outcome, so the
        forecast-settlement sweep knows which contracts to resolve. Returns ONE dict per
        CONTRACT — the EARLIEST open ``predicted_at``, carrying the identity the
        measurement publish needs. (The back-fill itself —
        :meth:`mark_settled_forecasts` — settles EVERY open row for the contract, so this
        dedup is only to pick a single identity per contract, not to choose which row to
        settle.) Fail-soft: empty list on no DB / error (never breaks the settle path).
        """
        db = self._db
        if db is None:
            return []
        try:
            rows = db.fetch_all_dicts(_OPEN_FORECAST_SELECT, (model_id, model_version, domain))
        except Exception:
            logger.debug(
                "AlphaEventLedger.open_forecast_contracts failed for %s/%s/%s",
                model_id,
                model_version,
                domain,
                exc_info=True,
            )
            return []
        by_contract: dict[str, dict[str, Any]] = {}
        for r in rows:  # ASC predicted_at → first seen per contract is the earliest
            cid = r.get("contract_id")
            if cid is not None:
                by_contract.setdefault(str(cid), r)
        return list(by_contract.values())

    def open_forecast_rows_for_domain(
        self, domain: str, *, limit: int = OPEN_FORECAST_DEFAULT_LIMIT
    ) -> list[dict[str, Any]]:
        """Open (unsettled, non-backtest) forecast rows for ``domain`` across ALL models.

        The ledger-driven sweep source (panel-approved re-key, 2026-07-01): the
        reconciler settles each row by its OWN carried ``(model_id, model_version)``
        instead of a config-derived identity — config drift (filesystem-pinned
        model_dir, missing [tournament] block, nonconforming checkpoint stem) starved
        weather/nhl/nfl settlement silently while recording kept working. Returns ONE
        dict per ``(contract_id, model_id, model_version)`` — the EARLIEST open
        ``predicted_at`` carries the identity the measurement publish needs (the
        back-fill itself settles EVERY open row for that identity). Rows with empty
        identity are excluded by the SELECT. Fail-soft: empty list on no DB / error.

        Cursor-paginated (task #4, P1b): ``limit`` is a PAGE size, not a cap on the
        return set. This loops ``_OPEN_FORECAST_DOMAIN_SELECT`` /
        ``_OPEN_FORECAST_DOMAIN_SELECT_PAGE``, resuming each page from the previous
        page's last row's ``(predicted_at, prediction_id)`` cursor, until a short page
        (< ``limit``) signals the end — so the return set is ALWAYS the complete open
        set for ``domain``, never a truncated single-page window. (Before this fix, a
        crypto event's ~188-bracket full-ladder recording × N concurrent events × 2
        identities routinely exceeded the fixed 500-row cap, silently dropping the
        excess brackets — a scalar-bracket partition never completes without every
        bracket, so the dropped event was invisible to the scorer.)

        The dedup is pushed down to SQL (``DISTINCT ON`` — see
        ``_OPEN_FORECAST_DOMAIN_SELECT``) so each page bounds *identities*, not raw
        rows; the Python dedup below is KEPT as a backstop for the in-memory unit
        FakeDbs, which return every row instead of executing the query (it is
        idempotent over already-deduped rows — the scoreboard #55 precedent). Such a
        fake normally returns everything on the FIRST call (a short page), so the loop
        still terminates after one page.
        """
        db = self._db
        if db is None:
            return []
        page_size = int(limit)
        all_rows: list[dict[str, Any]] = []
        cursor: tuple[Any, Any] | None = None
        try:
            for _ in range(_OPEN_FORECAST_MAX_PAGES):
                if cursor is None:
                    page = db.fetch_all_dicts(_OPEN_FORECAST_DOMAIN_SELECT, (domain, page_size))
                else:
                    page = db.fetch_all_dicts(
                        _OPEN_FORECAST_DOMAIN_SELECT_PAGE,
                        (domain, cursor[0], cursor[1], page_size),
                    )
                if not page:
                    break
                all_rows.extend(page)
                last = page[-1]
                cursor = (last.get("predicted_at"), last.get("prediction_id"))
                if len(page) < page_size:
                    break
            else:
                logger.warning(
                    "AlphaEventLedger.open_forecast_rows_for_domain: hit the %d-page "
                    "safety cap for domain=%s (%d rows fetched) — cursor may not be "
                    "advancing; returning what was fetched so far",
                    _OPEN_FORECAST_MAX_PAGES,
                    domain,
                    len(all_rows),
                )
        except Exception:
            logger.debug(
                "AlphaEventLedger.open_forecast_rows_for_domain failed for %s",
                domain,
                exc_info=True,
            )
            return []
        by_key: dict[tuple[str, str, Any], dict[str, Any]] = {}
        for r in all_rows:  # ASC predicted_at → first seen per identity is the earliest
            cid = r.get("contract_id")
            if cid is None:
                continue
            key = (str(cid), str(r.get("model_id")), r.get("model_version"))
            by_key.setdefault(key, r)
        return list(by_key.values())

    def mark_settled_forecasts(
        self,
        *,
        contract_id: str,
        model_id: str,
        model_version: int | None,
        outcome: bool,
        realized_value: float | None,
        settled_at: datetime,
        settle_reason: str = "forecast",
    ) -> int:
        """Back-fill EVERY open forecast row for one contract — ADR-021 #52-weather.

        Forecast-only settlement (no position ⇒ pnl=0): the settle sweep calls this
        DIRECTLY so the ledger is the source of truth and the write is failure-aware
        (the caller only suppresses the scanner + triggers the scoreboard on a ``>0``
        return). Settles ALL open rows for the contract, not a single ``prediction_id``:
        a process restart resets the in-memory record-once guard, so a re-scan can mint a
        second open row per contract — back-filling only one would orphan the rest and
        bloat the ledger. Idempotent via ``settled_at IS NULL`` (a re-run settles 0).
        Returns the number of rows settled; 0 on no DB / nothing-open / error (fail-soft).
        """
        db = self._db
        if db is None or model_version is None:
            return 0
        outcome_b = bool(outcome)
        settled_price = 100 if outcome_b else 0
        try:
            # CTE so a multi-row ``UPDATE ... RETURNING`` collapses to a single count row
            # (``execute_returning`` is fetchone). settle_reason marks the observe-only
            # provenance — 'forecast' for the live settle sweep (default), or a
            # 'reconciler_*' value when the M5 settlement reconciler back-fills an
            # aged-open row from cache/API; pnl/gross/cost are zeroed (never traded).
            row = db.execute_returning(
                "WITH upd AS ("
                "UPDATE alpha_event_ledger SET "
                "outcome=%s, settled_price_cents=%s, gross_pnl_cents=0, "
                "cost_cents=NULL, realized_pnl_cents=0, settled_at=%s, "
                "settle_reason=%s, realized_value=%s "
                "WHERE contract_id=%s AND model_id=%s AND model_version=%s "
                "AND settled_at IS NULL AND COALESCE(is_backtest, FALSE)=FALSE "
                "RETURNING 1) SELECT count(*) FROM upd",
                (
                    outcome_b,
                    settled_price,
                    settled_at,
                    str(settle_reason),
                    realized_value,
                    str(contract_id),
                    str(model_id),
                    int(model_version),
                ),
            )
        except Exception:
            logger.warning(
                "AlphaEventLedger.mark_settled_forecasts failed for %s",
                contract_id,
                exc_info=True,
            )
            return 0
        return int(row[0]) if row else 0

    def event_has_settled_bracket(
        self, *, event_ticker: str, model_id: str, model_version: int | None
    ) -> bool:
        """Does this scalar-bracket EVENT already have ANY settled bracket?

        ADR-021 #44 reconciliation guard (panel review): the crypto sweep computes
        the partition's exactly-one-YES check over OPEN rows only. If some brackets of
        the event were already settled (by another path, or by a prior partial settle
        of this sweep after a transient failure), that open-subset check is meaningless
        — it can validate a partial partition or stall. So the sweep refuses any event
        that already has a settled bracket; only an all-open partition is resolved
        jointly. Fail-CLOSED: on a missing key / DB error this returns ``True`` ("treat
        as touched, do not settle") so a verification failure never settles a partial
        partition.
        """
        db = self._db
        if db is None or not event_ticker or model_version is None:
            return True  # can't verify the partition is clean → do not settle
        try:
            row = db.execute_returning(
                "SELECT 1 FROM alpha_event_ledger "
                "WHERE event_ticker = %s AND model_id = %s AND model_version = %s "
                "AND settled_at IS NOT NULL AND COALESCE(is_backtest, FALSE) = FALSE "
                "LIMIT 1",
                (str(event_ticker), str(model_id), int(model_version)),
            )
        except Exception:
            logger.warning(
                "AlphaEventLedger.event_has_settled_bracket failed for %s",
                event_ticker,
                exc_info=True,
            )
            return True  # fail-closed
        return row is not None

    # -- Phase 1: prediction --------------------------------------------------

    def record_prediction(
        self,
        signal: Signal,
        *,
        market_price_cents: int | None = None,
        quote_bid_cents: int | None = None,
        quote_ask_cents: int | None = None,
        quote_observed_at: datetime | None = None,
        predicted_rank: int | None = None,
        event_ticker: str | None = None,
        horizon_bucket: str | None = None,
        strike_type: str | None = None,
        floor_strike: float | None = None,
        cap_strike: float | None = None,
        is_backtest: bool = False,
        record_only: bool = False,
    ) -> str | None:
        """Insert the open (unsettled) ledger row for one prediction.

        Reads the provenance spine off ``signal.metadata`` (stamped by
        :func:`mint_signal_provenance`). Returns the ``prediction_id`` on a
        successful insert, else ``None`` (missing provenance, no DB, or a write
        error — all logged, never raised). Idempotent via the table's natural
        key (``ON CONFLICT DO NOTHING``).

        ``record_only`` (P1b) tags a row minted purely to complete a
        scalar-bracket partition's forecast ladder (quantity=0, no position) —
        NOT part of the natural key, so it never affects idempotency.

        ``quote_bid_cents`` / ``quote_ask_cents`` / ``quote_observed_at`` are the
        RAW two-sided touch and when the venue showed it, stored alongside — never
        instead of — ``market_price_cents``. They are NOT side-relative: the bid is
        always the YES bid whichever side was taken. That is what makes a market
        baseline built from them independent of the model that took the side, which
        ``market_price_cents`` alone can never be (see migration 061). Omitted or
        ``None`` = the quote was not observed; there is no fallback and no
        derivation, because a fabricated quote is what this whole path exists to
        stop being.

        ``prob_convention`` / ``prob_convention_basis`` (migration 071) record WHICH
        EVENT ``predicted_prob`` is a probability of. They come only from the
        producer's declaration on ``signal.metadata`` (see
        :mod:`sibyl.learning.prob_convention`) and default to ``'unknown'``, the value
        a scoring consumer refuses. The label never changes the recorded value.
        """
        try:
            return self._record_prediction(
                signal,
                market_price_cents=market_price_cents,
                quote_bid_cents=quote_bid_cents,
                quote_ask_cents=quote_ask_cents,
                quote_observed_at=quote_observed_at,
                predicted_rank=predicted_rank,
                event_ticker=event_ticker,
                horizon_bucket=horizon_bucket,
                strike_type=strike_type,
                floor_strike=floor_strike,
                cap_strike=cap_strike,
                is_backtest=is_backtest,
                record_only=record_only,
            )
        except Exception:
            logger.warning(
                "AlphaEventLedger.record_prediction failed for %s",
                getattr(signal, "contract_id", "?"),
                exc_info=True,
            )
            return None

    def _record_prediction(
        self,
        signal: Signal,
        *,
        market_price_cents: int | None,
        quote_bid_cents: int | None,
        quote_ask_cents: int | None,
        quote_observed_at: datetime | None,
        predicted_rank: int | None,
        event_ticker: str | None,
        horizon_bucket: str | None,
        strike_type: str | None,
        floor_strike: float | None,
        cap_strike: float | None,
        is_backtest: bool,
        record_only: bool = False,
    ) -> str | None:
        meta: dict[str, Any] = dict(signal.metadata or {})
        model_id = meta.get("model_id")
        model_version = meta.get("model_version")
        # model_id is NOT NULL + FK; model_version is NOT NULL. Without both we
        # cannot honestly attribute the prediction — skip rather than fabricate.
        if not model_id or model_version is None:
            # Panel review: this is the measurement instrument — a silent drop
            # here biases the IC denominator (under-counts predictions exactly
            # when the registry is flapping). Make it LOUD + counted, never a
            # debug whisper. Provenance should be self-contained on the signal
            # at mint time so this rarely fires (followup: stamp version at mint).
            self.skipped_missing_identity += 1
            logger.warning(
                "AlphaEventLedger: DROPPING prediction %s — unresolved model "
                "identity (model_id=%r model_version=%r); skipped=%d",
                getattr(signal, "contract_id", "?"),
                model_id,
                model_version,
                self.skipped_missing_identity,
            )
            return None

        prediction_id = meta.get("prediction_id") or uuid.uuid4().hex
        # Convenience fallback for callers that simply omit the quote. It must NOT
        # fire when the caller has explicitly declared there was no quote, or the
        # sentinel the synthesizer stuffed into the non-optional
        # ``Signal.price_cents`` gets laundered back into the MEASUREMENT column —
        # which is exactly how ~1.03M rows came to read 50c. `market_price_cents`
        # is not informational: `_market_rps_for_event` builds the entire market
        # baseline from it and disqualifies any event containing a 50.
        if market_price_cents is None and not meta.get(MARKET_PRICE_UNKNOWN_KEY):
            market_price_cents = getattr(signal, "price_cents", None)
        side = getattr(getattr(signal, "side", None), "value", None)
        contract_id = signal.contract_id
        if event_ticker is None:
            event_ticker = _default_event_ticker(contract_id)
        predicted_at = getattr(signal, "created_at", None) or datetime.now(UTC)

        # ADR-021 #24: record the calibrated P(YES) FORECAST, not signal.model_prob
        # (which is the TRADED-side bet-confidence after directional.py's NO-side
        # flip — correct for sizing, wrong for scoring). forecast_prob is stamped at
        # mint time; fall back to model_prob for signal paths that don't flip / older
        # rows. TRIPWIRE: a side='no' signal taking the fallback IS the corruption
        # (P(bet side) recorded as P(YES)) — count + warn, never silent, so the
        # signal_ensemble class of bug can never again pass unnoticed for months.
        if "forecast_prob" in meta:
            predicted_prob = float(meta["forecast_prob"])
        else:
            predicted_prob = float(signal.model_prob)
            if str(side or "").lower() == "no":
                _note_side_relative_no_fallback(str(model_id), contract_id)
        # Migration 071: the LABEL for the value just chosen. It is resolved from the
        # producer's declaration and never changes `predicted_prob`.
        prob_convention, prob_convention_basis = _resolve_prob_convention(
            meta, model_id=str(model_id), contract_id=contract_id
        )

        values = (
            prediction_id,
            meta.get("trace_id"),
            str(model_id),
            int(model_version),
            meta.get("model_dir"),
            meta.get("challenger_name"),
            meta.get("feature_set_id"),
            getattr(signal, "domain", "") or "",
            getattr(signal, "strategy", None),
            meta.get("regime_id"),
            contract_id,
            event_ticker,
            predicted_prob,
            predicted_rank,
            int(market_price_cents) if market_price_cents is not None else None,
            int(quote_bid_cents) if quote_bid_cents is not None else None,
            int(quote_ask_cents) if quote_ask_cents is not None else None,
            quote_observed_at,
            _ledger_edge_cents(signal, meta),
            side,
            bool(side),
            predicted_at,
            horizon_bucket,
            strike_type,
            floor_strike,
            cap_strike,
            bool(is_backtest),
            bool(record_only),
            prob_convention,
            prob_convention_basis,
        )

        db = self._db
        if db is None:
            return None

        placeholders = ", ".join(["%s"] * len(self._INSERT_COLUMNS))
        cols = ", ".join(self._INSERT_COLUMNS)
        db.execute(
            f"INSERT INTO alpha_event_ledger ({cols}) VALUES ({placeholders}) "
            "ON CONFLICT ON CONSTRAINT alpha_event_ledger_natural_key DO NOTHING",
            values,
        )
        logger.debug(
            "AlphaEventLedger: recorded prediction %s (%s / %s v%s)",
            prediction_id,
            contract_id,
            model_id,
            model_version,
        )
        return prediction_id

    # -- Phase 2: settlement --------------------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        """SettlementBus subscriber entrypoint (ADR-021 §1c, wired in PR-2).

        Adapts the ``SettlementSubscriber`` protocol (``on_settlement``) onto
        :meth:`mark_settled`. ``is_backtest`` is detected from an explicit marker
        on the event when present — walk_forward_live publishes to its OWN
        ``SettlementBus`` (not the factory hub), so production never sees backtest
        events, but the gate is honoured defensively. ``mark_settled`` is itself
        fail-soft, so this never raises into the bus.
        SINGLE-SETTLER for crypto (P1b follow-up, 2026-07-15, panel-unanimous):
        crypto scalar-bracket rows are settled ONLY by the dedicated joint sweep
        (``LiveTrader._settle_crypto_brackets`` → :meth:`mark_settled_forecasts`,
        authoritative Kalshi per-contract results, whole-partition-or-nothing).
        The bus path here is the PAPER BOOK settling its traded positions — live
        soak (KXBTC-26JUL1422) showed it back-filling paper-position PnL onto
        ``record_only`` FORECAST rows seconds before the sweep, which tripped the
        fail-closed ``event_has_settled_bracket`` guard and stranded the other
        ~180 brackets open forever (the sweep's exactly-one-YES check is only
        meaningful over an all-open partition). Post-P1b every crypto ledger row
        is a forecast (single-writer), so the symmetric invariant is single-
        settler: skip crypto here; paper-book PnL stays in the paper book.
        Non-crypto domains are unchanged.
        """
        if str(getattr(event, "domain", "") or "").strip().lower() == "crypto":
            return
        is_bt = bool(getattr(event, "is_backtest", False))
        self.mark_settled(event, is_backtest=is_bt)

    def mark_settled(
        self,
        event: SettlementEvent,
        *,
        is_backtest: bool = False,
        cost_cents: int | None = None,
        settle_reason: str | None = None,
        quantity: int | None = None,
    ) -> bool:
        """Back-fill the settlement onto the open row (ADR-021 §1c).

        Matched by ``prediction_id`` (preferred) else the natural key. Returns
        ``True`` iff a row was written. Dedups on ``(contract_id, settled_at)``
        and drops ``is_backtest`` events (backtest pollution gate). Fail-soft.

        ``cost_cents`` is a MEASURED cost (venue TCA) and always wins. When it is
        absent and the event carries none, ``quantity`` (contracts filled) lets
        the ledger derive Kalshi's deterministic taker fee — see
        :meth:`_derive_cost_cents`. Without a quantity the column stays NULL: the
        explicit "un-costed / gross" flag, never a guess.
        """
        try:
            return self._mark_settled(
                event,
                is_backtest=is_backtest,
                cost_cents=cost_cents,
                settle_reason=settle_reason,
                quantity=quantity,
            )
        except Exception:
            logger.warning(
                "AlphaEventLedger.mark_settled failed for %s",
                getattr(event, "contract_id", "?"),
                exc_info=True,
            )
            return False

    def _derive_cost_cents(
        self,
        event: SettlementEvent,
        *,
        quantity: int | None,
        settle_reason: str | None,
    ) -> int | None:
        """Kalshi's deterministic entry taker fee for this settle, or ``None``.

        The ledger's ``cost_cents`` column had NO producer anywhere in the
        codebase (audit 2026-08-01), so ``realized_pnl_cents == gross_pnl_cents``
        on every settled row while the docstring promised a net figure, and the
        derived "realized = gross − cost" invariant could never fail. This is the
        producer, deliberately narrow.

        Derives ONLY from inputs we actually have, and returns ``None`` (⇒ the
        column stays NULL, the honest "un-costed" flag) whenever any of them is
        missing — a fabricated cost is strictly worse than an absent one:

        * ``quantity`` — contracts filled. Carried on ``SettlementEvent`` since
          WS-3 (populated by genuine position settles from the pre-settle fill
          qty; forecast-sweep and record-only publishes carry ``None``). Read
          from the explicit kwarg first, then from the event attribute.
          Deliberately NOT reconstructed from ``gross_pnl_cents / (100 − entry)``:
          that inversion assumes a single-price fill and silently invents a
          quantity for partial fills, which is the fabrication class this exists
          to avoid.
        * ``domain`` ∈ :data:`KALSHI_FEE_DOMAINS` — Kalshi's schedule is not a
          general cost model.
        * ``entry_price_cents`` ∈ 1..99 — a real fill price, not a 0/100 sentinel.
        * a ``settle_reason`` outside :data:`FORECAST_SETTLE_REASONS` — a forecast
          or reconciler settle had no position and therefore paid no fee.

        HISTORICAL ROWS ARE NEVER TOUCHED. This runs only on the settle write, and
        that write is gated on ``settled_at IS NULL`` (or the one documented
        forecast→executed upgrade). Rows that settled before this producer existed
        keep ``cost_cents IS NULL`` permanently — back-filling a computed fee onto
        them would invent a charge the venue never made. ``measurement_health``'s
        ``cost_accounting`` check reports that un-costed history explicitly rather
        than letting it read as a green net-accounting pass.
        """
        if settle_reason is not None and settle_reason in FORECAST_SETTLE_REASONS:
            return None
        if quantity is None:
            quantity = getattr(event, "quantity", None)
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
            return None
        domain = str(getattr(event, "domain", "") or "").strip().lower()
        if domain not in KALSHI_FEE_DOMAINS:
            return None
        entry = getattr(event, "entry_price_cents", None)
        if entry is None:
            return None
        try:
            entry_i = int(entry)
        except (TypeError, ValueError):
            return None
        if entry_i <= 0 or entry_i >= 100:
            return None
        return kalshi_fee_cents(entry_i, quantity)

    def _mark_settled(
        self,
        event: SettlementEvent,
        *,
        is_backtest: bool,
        cost_cents: int | None,
        settle_reason: str | None,
        quantity: int | None = None,
    ) -> bool:
        # Backtest pollution gate: synthetic settlements never enter the ledger.
        if is_backtest:
            return False

        # Replay dedup (highest-severity gotcha): PgEventBus replays 24h on
        # restart + NOTIFY-fans cross-process.
        key = self._settlement_key(event)
        if key in self._seen:
            logger.debug("AlphaEventLedger: duplicate settlement %s ignored", key)
            return False
        self._seen.add(key)

        db = self._db
        if db is None:
            return False

        # Resolved BEFORE the cost so the producer can refuse a forecast settle
        # (no position ⇒ no fee). Also used for the open-row upgrade clause below.
        reason = settle_reason or getattr(event, "settle_reason", None)

        gross = int(getattr(event, "realized_pnl_cents", 0) or 0)
        # Cost precedence: an explicitly MEASURED cost (venue TCA) > a cost the
        # event carries > the venue's deterministic fee rule, derived only from
        # inputs we actually have. When none of the three yields a number the
        # column stays NULL — the explicit "un-costed / gross" flag.
        cost = cost_cents if cost_cents is not None else getattr(event, "cost_cents", None)
        if cost is None:
            cost = self._derive_cost_cents(event, quantity=quantity, settle_reason=reason)
        # Gross vs net: subtract cost only when known; a NULL cost is the
        # explicit "un-costed / gross" flag (never trust gross as net).
        realized = gross - int(cost) if cost is not None else gross
        outcome = bool(event.outcome)
        settled_price = 100 if outcome else 0
        settled_at = event.settled_at
        opened_at = getattr(event, "opened_at", None)
        ttr_hours: float | None = None
        if opened_at is not None and isinstance(settled_at, datetime):
            try:
                ttr_hours = (settled_at - opened_at).total_seconds() / 3600.0
            except Exception:
                ttr_hours = None

        cost_val = int(cost) if cost is not None else None
        # ADR-021 #52-weather (DECISION 1): persist the true realized scalar when the
        # event carries it (weather stamps the observed NWS value); NULL for every
        # other domain. Read back by the CRPS ledger SELECT; the scorer prefers it over
        # the ladder-density-dependent boundary derivation.
        realized_value = getattr(event, "realized_value", None)
        settle_fields = (
            outcome,
            settled_price,
            gross,
            cost_val,
            realized,
            settled_at,
            reason,
            ttr_hours,
            realized_value,
        )

        prediction_id = getattr(event, "prediction_id", None)

        # A row the settle sweep already settled observe-only (see
        # `_SWEEP_SETTLED_UPGRADEABLE`) is UPGRADEABLE by a genuine position settle — the
        # sweep must never permanently block real executed PnL from landing (panel
        # landmine: cross-book race — a domain-scoped sweep can settle a contract another
        # book holds as a position; first-writer-wins would zero the executed row
        # forever). The clause admitted only 'forecast', and since #2313 the weather
        # sweep settles as the venue's reason, so such positions matched NO row and were
        # dropped as UNMATCHED (#2353). How the upgraded row's reason and scalar are
        # written: see `_SETTLE_SET`. Observe-only settles never upgrade: 'forecast' and
        # the 'reconciler_*' back-fills (all of FORECAST_SETTLE_REASONS) are no position,
        # so they may only settle an OPEN row. The outer parentheses are load-bearing:
        # without them the OR would reach every sweep-settled row in the table.
        open_clause = (
            f"AND (settled_at IS NULL OR {_SWEEP_SETTLED_UPGRADEABLE}) "
            if reason not in FORECAST_SETTLE_REASONS
            else "AND settled_at IS NULL "
        )

        # 1) Update the open row by prediction_id (preferred).
        if prediction_id:
            row = db.execute_returning(
                "UPDATE alpha_event_ledger SET "
                + _SETTLE_SET
                + "WHERE prediction_id=%s "
                + open_clause
                + "RETURNING prediction_id",
                (*settle_fields, prediction_id),
            )
            if row is not None:
                return True

        # 2) Fall back to the natural key when the event carries model identity.
        model_id = getattr(event, "model_id", None)
        model_version = getattr(event, "model_version", None)
        if model_id and model_version is not None and opened_at is not None:
            row = db.execute_returning(
                "UPDATE alpha_event_ledger SET "
                + _SETTLE_SET
                + "WHERE model_id=%s AND model_version=%s AND contract_id=%s "
                "AND predicted_at=%s " + open_clause + "RETURNING prediction_id",
                (
                    *settle_fields,
                    str(model_id),
                    int(model_version),
                    event.contract_id,
                    opened_at,
                ),
            )
            if row is not None:
                return True

        # 3) No open prediction row to back-fill (legacy / un-minted signal / a
        #    prediction skipped at record time). Panel review BLOCKED the prior
        #    "settlement-only INSERT" here: fabricating a prediction_id + a
        #    synthetic predicted_at (= opened_at/settled_at) creates a PHANTOM
        #    row that no future real prediction can match on the natural key,
        #    corrupting the IC numerator with a settlement that has no model
        #    prediction to score against. The canonical ledger holds ONLY real
        #    prediction→settlement joins — an unmatched settlement is counted +
        #    logged (visible), never inserted as a phantom. (Capturing unmatched
        #    settlements for reconciliation, if ever needed, belongs in a
        #    separate table, not the canonical measurement ledger.)
        if not prediction_id and not model_id:
            # No identity at all: the settling book has no ledger identity (e.g. the
            # weather-ensemble book, #2357), so there is no row it could match. Not a
            # failure, and counted apart so it does not dilute the genuine misses
            # below. A book that HAS an identity always stamps its model_id on the
            # event (LiveTrader._settle_expired), so a lost registry lands below.
            self.unmatched_no_identity += 1
            logger.info(
                "AlphaEventLedger: settlement %s carries no ledger identity (no "
                "prediction_id, no model_id); not matched, by design. "
                "no_identity=%d",
                key,
                self.unmatched_no_identity,
            )
            return False
        self.unmatched_settlements += 1
        logger.warning(
            "AlphaEventLedger: UNMATCHED settlement %s (no open prediction row); "
            "not inserting a phantom row. unmatched=%d",
            key,
            self.unmatched_settlements,
        )
        return False


def _default_event_ticker(contract_id: str) -> str:
    """Best-effort dedup spine: strip a trailing ``-TEAM`` suffix.

    Binary games list two contracts per event (correlated-bet trap); the
    event_ticker is the shared key. Multi-outcome / scalar-bracket families get
    a more precise key from their parser at the per-domain wiring (PR-3); this
    is the conservative default.
    """
    if "-" in contract_id:
        return contract_id.rsplit("-", 1)[0]
    return contract_id
