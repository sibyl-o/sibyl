"""ADR-021 Phase-1 production-quality scoreboard (P1-2).

The first real, model-attributed, longitudinal quality series. A
:class:`ScoreboardSubscriber` listens on the settlement bus; on each settlement
it reads the back-filled ``alpha_event_ledger`` rows for the settling
``(model_id, model_version, domain)`` over a rolling window, computes the
quality metrics with bootstrap CIs, persists a time-series point to
``model_performance_series`` (PG, SoT), and mirrors the headline to
``data/<domain>/rolling_ic.jsonl`` in the exact shape the portal's
``/api/portal/rolling-ic`` reader parses — so the NFL panel flips from
``not_tracked`` to a live number with ZERO portal code change.

PR-2 scope is **NFL only** (``ScoreboardConfig.domains``); the other binary
domains fan out in PR-3. Equities is deliberately untouched — it stays served by
``festina_composite_stats`` (no double-write).

Panel marching orders honoured here
-----------------------------------
* **Signal quality vs executed quality are NOT conflated.** Two distinct blocks:
  - *signal* — the model's probabilistic skill (Brier, log-loss, ECE, rank IC,
    hit-rate, edge-vs-market). Measures the MODEL, over every settled prediction
    regardless of whether it was filled.
  - *executed* — the realized economics of acting on it (realized return
    gross/net, P&L hit-rate). Measures EXECUTION, over the filled subset only.
  A model can have a great Brier and a terrible realized return; surfacing them
  separately is the whole point.
* **Rolling window is an explicit named config** (:class:`ScoreboardConfig`),
  not buried in the subscriber. Default ``window_days=365`` (a full NFL season +
  offseason; also matches the portal reader's default window).
* **Gross vs net: a NULL ``cost_cents`` is NEVER cast to 0.** The net
  (after-costs) return is computed ONLY over rows with a known cost; if none have
  a cost, the net series is ``None`` and the GROSS series is reported, labelled
  gross. They are kept separate.
* **Ledger-health counters are surfaced** (``skipped_missing_identity`` /
  ``unmatched_settlements`` from the ledger, plus the scoreboard's own
  ``skipped_no_identity`` / cohort sizes) so a biased denominator is visible.
* **Fail-soft:** any scoreboard read/compute/write failure is logged and
  swallowed — it must never break the settle path.

Replay double-count (the 11x economics gotcha): dedup on the same
``(prediction_id|contract_id|settled_at)`` key the ledger uses, via a per-process
seen-set. The DB-level backstop (ADR-021 Phase-2, migration 041) is the
``model_performance_series`` natural key keyed on ``window_anchor`` (= MAX
settled_at of the scored window) IN PLACE OF ``computed_at``: a genuinely-new
settlement advances the anchor (a new longitudinal point), while a replay/restart
re-scoring the SAME settlement set reproduces the anchor → ``ON CONFLICT DO
UPDATE`` upserts the existing point rather than appending a duplicate. The
per-process seen-set still short-circuits the common case before any DB I/O; the
upsert is the durable backstop for the case it can't see (an in-memory seen-set
is empty after a restart).
"""

from __future__ import annotations

import atexit
import json
import logging
import math
import queue
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np

from sibyl.monitoring.scoreboard_metrics import (
    DEFAULT_BOOTSTRAP_N,
    DEFAULT_BOOTSTRAP_SEED,
    DEFAULT_CONFIDENCE,
    DEFAULT_MIN_N_FOR_CI,
    EQUITIES_COMPOSITE_METRIC_KIND,
    SmallSampleConfig,
    bootstrap_brier_ci,
    bootstrap_mean_ci,
    bootstrap_rank_ic_ci,
    brier_score,
    expected_calibration_error,
    guard_small_sample,
    log_loss,
    partition_sum_coherent,
    rank_ic,
    ranked_probability_score,
    top1_hit,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sibyl.learning.settlement_bus import SettlementEvent
    from sibyl.monitoring.weather_crps import WeatherCrpsResult

logger = logging.getLogger(__name__)

# Repo root resolution mirrors ops_dashboard (Path(__file__).parents[3]) so the
# sidecar lands at <repo>/data/<domain>/rolling_ic.jsonl — the exact path the
# portal reader globs (it derives project_root the same way).
_REPO_ROOT = Path(__file__).resolve().parents[3]


class _DbLike(Protocol):
    """The slice of ``SibylDatabase`` the scoreboard needs (lets tests inject a fake)."""

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...

    def execute(self, query: str, params: tuple[Any, ...] | None = ...) -> None: ...


@dataclass(frozen=True)
class ScoreboardConfig:
    """Explicit, named knobs for the scoreboard (panel order: the window is not
    buried in the subscriber)."""

    # Rolling window over which the series point is computed. 365d = a full NFL
    # season + offseason, and matches the portal /api/portal/rolling-ic default.
    window_days: int = 365
    # Binary domains the scoreboard is live for (Brier / rank-IC scoring). PR-2 =
    # NFL only; PR-3b adds mlb (pure binary games, deduped one-event-one-binary);
    # nhl (2026-07-01) is the same pure-binary moneyline shape as mlb. Scalar-bracket
    # (crypto) domains are routed SEPARATELY (``scalar_bracket_domains``) because their
    # authoritative score is event-level RPS, not per-row Brier — keep them OUT of this
    # tuple. Weather is CRPS (``crps_domains``). economics (WS-3, master measurement
    # plan 2026-08-05) is the INTERIM binary-strikes series: its threshold strikes
    # (KXGDP/KXCPI/KXPAYROLLS/KXRATECUTCOUNT — independent above/below claims) Brier
    # cleanly, while the Fed partition (KXFEDDECISION, exactly-one-of) is excluded by
    # the ticker-prefix guard until a per-prefix shape router exists — do NOT
    # binary-score a partition. This tuple MUST stay in sync with
    # live_trader._LEDGER_DOMAINS for binary domains (see the gate-consistency test)
    # — a one-sided add silently produces rows-with-no-series.
    domains: tuple[str, ...] = ("nfl", "mlb", "nhl", "economics")
    # Scalar-bracket (mutually-exclusive ORDERED partition) domains scored with
    # event-level RPS (ADR-021 PR-3a). Crypto first; weather follows once its
    # ladder geometry is stamped onto the ledger.
    scalar_bracket_domains: tuple[str, ...] = ("crypto",)
    # CRPS-over-the-ladder (CUMULATIVE threshold ladder = a discretized CDF of one
    # scalar) domains scored with event-level CRPS (ADR-021 #52-weather, operator-
    # approved 2026-06-29). A cumulative ladder is NEITHER a per-row binary (Brier is
    # denser-ladder biased) NOR a mutually-exclusive partition (RPS needs exactly one
    # YES; a ladder settles MANY), so it is routed SEPARATELY here. ACTIVATED for
    # weather (paper soak): kept in sync with ``live_trader._LEDGER_DOMAINS`` (the
    # gate-consistency test enforces the pair) and the weather settler stamps the
    # observed value onto its SettlementEvent. The scoreboard is observe-only, so this
    # is a measurement series — it never touches the order path.
    crps_domains: tuple[str, ...] = ("weather",)
    # Rolling window for a scalar-bracket recompute, bounded by EVENT COUNT (not
    # days): crypto event density (hourly/daily partitions) is far higher than a
    # weekly NFL cadence, so a day-window would either be a huge row scan or a
    # noisy one-point series. The N most-recently-settled events are scored.
    scalar_window_events: int = 500
    # Bootstrap CI controls (config-driven per the promote spec; seed documented
    # so the CI is reproducible).
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED
    confidence: float = DEFAULT_CONFIDENCE
    n_bins: int = 10
    # Minimum settled predictions before a series point is written at all.
    min_observations: int = 1
    # Small-sample CI guards (ADR-021 Phase-2 PR-B). A persisted CI on fewer than
    # ``min_n_for_ci`` observations is written NULL (ABSENT, not tentative) and the
    # row's ``low_sample`` column is set; a CI wider than ``max_ci_halfwidth`` (when
    # set) is kept but ALSO flags ``low_sample`` (underpowered despite the count).
    # These named knobs drive BOTH the binary (NFL) and scalar-bracket (crypto)
    # persist paths; the equities path takes its own kwargs (a cross-sectional
    # rebalance has its own per-domain floor). Defaults are conservative: the count
    # floor is on, the width ceiling off (None) until calibrated per metric.
    min_n_for_ci: int = DEFAULT_MIN_N_FOR_CI
    max_ci_halfwidth: float | None = None
    # NFL does not yet stamp a horizon bucket (PR-3); the aggregate row uses this.
    horizon_bucket: str = "all"
    # Where the JSONL sidecar tree lives (overridable for tests).
    data_root: Path = field(default_factory=lambda: _REPO_ROOT / "data")

    @property
    def small_sample(self) -> SmallSampleConfig:
        """The small-sample guard config derived from the named knobs above."""
        return SmallSampleConfig(
            min_n_for_ci=self.min_n_for_ci, max_ci_halfwidth=self.max_ci_halfwidth
        )


@dataclass(frozen=True)
class CohortMetrics:
    """One cohort's metric block (signal OR executed)."""

    n: int
    # Signal (probabilistic-skill) metrics — None when not computable for the cohort.
    brier: float | None = None
    brier_ci_low: float | None = None
    brier_ci_high: float | None = None
    log_loss: float | None = None
    ece: float | None = None
    rank_ic: float | None = None
    rank_ic_ci_low: float | None = None
    rank_ic_ci_high: float | None = None
    hit_rate: float | None = None
    edge_vs_market: float | None = None
    n_directional: int = 0  # side_known subset used for rank IC / hit-rate
    # Executed (realized-economics) metrics.
    realized_return_gross: float | None = None
    realized_return_net: float | None = None
    n_costed: int = 0  # rows with a known cost (the net series denominator)

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "brier": self.brier,
            "brier_ci_low": self.brier_ci_low,
            "brier_ci_high": self.brier_ci_high,
            "log_loss": self.log_loss,
            "ece": self.ece,
            "rank_ic": self.rank_ic,
            "rank_ic_ci_low": self.rank_ic_ci_low,
            "rank_ic_ci_high": self.rank_ic_ci_high,
            "hit_rate": self.hit_rate,
            "edge_vs_market": self.edge_vs_market,
            "n_directional": self.n_directional,
            "realized_return_gross": self.realized_return_gross,
            "realized_return_net": self.realized_return_net,
            "n_costed": self.n_costed,
        }


@dataclass(frozen=True)
class ScoreboardResult:
    """Computed scoreboard for one ``(model_id, model_version, domain)``."""

    model_id: str
    model_version: int
    domain: str
    horizon_bucket: str
    window_days: int
    computed_at: datetime
    # Deterministic idempotency anchor = MAX settled_at of the scored window (the
    # latest settlement this point reflects). The longitudinal natural key, in
    # PLACE OF computed_at: a genuinely-new settlement advances it (a new point);
    # a replay re-scoring the same settlement set reproduces it (an upsert, not a
    # duplicate). None only when no settled rows were scored (never persisted).
    window_anchor: datetime | None
    metric_kind: str  # 'brier' for binary domains (authoritative scoring metric)
    signal: CohortMetrics
    executed: CohortMetrics
    # Health / honesty fields (panel order: a biased denominator must be visible).
    health: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "domain": self.domain,
            "horizon_bucket": self.horizon_bucket,
            "window_days": self.window_days,
            "computed_at": self.computed_at.isoformat(),
            "window_anchor": self.window_anchor.isoformat() if self.window_anchor else None,
            "metric_kind": self.metric_kind,
            "signal": self.signal.to_dict(),
            "executed": self.executed.to_dict(),
            "health": dict(self.health),
        }


# ── Pure compute (DB-free, unit-testable) ──────────────────────────────────


def _to_bool(v: Any) -> bool | None:
    if v is None:
        return None
    return bool(v)


def _max_settled_at(rows: Sequence[dict[str, Any]]) -> datetime | None:
    """MAX ``settled_at`` over the rows (the latest settlement reflected) — the
    deterministic ``window_anchor`` for the longitudinal natural key. Open rows
    (NULL ``settled_at``) and rows lacking the column are ignored. Returns None
    only when no row carries a settled_at."""
    settled = [s for r in rows if (s := r.get("settled_at")) is not None]
    return max(settled) if settled else None


def compute_scoreboard(
    rows: Sequence[dict[str, Any]],
    *,
    model_id: str,
    model_version: int,
    domain: str,
    config: ScoreboardConfig,
    metric_kind: str = "brier",
    computed_at: datetime | None = None,
) -> ScoreboardResult:
    """Compute the signal + executed metric blocks from settled ledger rows.

    Pure: takes already-fetched ledger rows (dicts), returns a
    :class:`ScoreboardResult`. The DB read lives in the subscriber. Each row is
    expected to carry: ``predicted_prob``, ``outcome``, ``side_known``,
    ``market_price_cents``, ``gross_pnl_cents``, ``cost_cents``,
    ``realized_pnl_cents``.

    Cohorts (panel: signal != executed):
      * **signal** = every settled row with an outcome (measures the MODEL).
        Brier / log-loss / ECE over ALL of them (incl. ``side_known=False`` —
        those carry a valid prob+outcome). rank IC / hit-rate over the
        ``side_known=True`` subset only (directional-skill attribution; ADR-021
        §3 excludes side-less settlements from directional skill).
      * **executed** = the filled subset (``gross_pnl_cents`` present); measures
        EXECUTION. Realized return gross over all filled rows with a known entry
        basis; realized return NET over the cost-known subset only (a NULL cost
        is never cast to 0).
    """
    computed_at = computed_at or datetime.now(UTC)

    # Idempotency anchor: the MAX settled_at over the scored rows = the latest
    # settlement this point reflects. A new settlement advances it (a new point);
    # a replay over the same settlement set reproduces it (an upsert, not a
    # duplicate). None only when no row carries a settled_at (pure-compute callers
    # that omit it never persist).
    window_anchor = _max_settled_at(rows)

    # --- Signal cohort: every settled row with an outcome + a probability. ---
    sig_prob: list[float] = []
    sig_out: list[float] = []
    # Directional subset (side_known) for rank-IC / hit-rate.
    dir_prob: list[float] = []
    dir_out: list[float] = []
    # Edge-vs-market over rows that carry a market price at entry.
    edges: list[float] = []

    # --- Executed cohort: filled rows (gross P&L present). ---
    exec_gross_ret: list[float] = []  # gross_pnl / entry_basis
    exec_net_ret: list[float] = []  # (gross-cost)/entry_basis over cost-known rows
    exec_win: list[float] = []  # gross_pnl > 0
    n_executed = 0
    n_costed = 0

    for r in rows:
        prob = r.get("predicted_prob")
        outcome = _to_bool(r.get("outcome"))
        if prob is None or outcome is None:
            continue
        prob_f = float(prob)
        out_f = 1.0 if outcome else 0.0
        sig_prob.append(prob_f)
        sig_out.append(out_f)

        side_known = r.get("side_known")
        side_known = True if side_known is None else bool(side_known)
        if side_known:
            dir_prob.append(prob_f)
            dir_out.append(out_f)

        # Edge compares a P(YES) forecast against the MARKET's P(YES), so the
        # traded-side price has to be canonicalized first — otherwise every
        # NO-side row contributes an edge measured against 1 - p.
        #
        # The 50c paper-daemon placeholder is screened HERE, on the raw value,
        # for the same reason `_market_rps_for_event` does it in its own caller:
        # the sentinel is crypto-specific, and this loop also serves BINARY
        # domains where 50c is a legitimate quote. So the screen is conditioned
        # on the domain rather than living in the shared converter.
        #
        # Note this is a NEW screen, not a restored one: main computed
        # `100.0 * prob_f - float(mkt)` with no placeholder check at all, so
        # every crypto placeholder row has always contributed an edge measured
        # against a quote the daemon invented. Fixed while the polarity of this
        # same expression was already being corrected.
        # No value-based placeholder screen here either — same argument as
        # `_market_rps_for_event`: absence is NULL now, 50c is a real (and the most
        # likely) price, and keeping the screen on one of the two paths would leave
        # the module with two conventions for "unknown quote". `canonical_market_
        # p_yes_cents` returns None for NULL, which is the whole test.
        mkt = canonical_market_p_yes_cents(r)
        if mkt is not None:
            edges.append(100.0 * prob_f - mkt)

        # Executed (filled) — gross P&L present.
        gross = r.get("gross_pnl_cents")
        if gross is not None:
            n_executed += 1
            gross_f = float(gross)
            exec_win.append(1.0 if gross_f > 0 else 0.0)
            # DELIBERATELY the raw stored value, NOT the canonical P(YES): this
            # is the fill COST BASIS, and for a NO fill the basis really is
            # 100 - bid, which is what was paid. Canonicalizing here would
            # silently corrupt every NO-side realized return.
            entry = r.get("market_price_cents")
            if entry is not None and float(entry) != 0.0:
                basis = abs(float(entry))
                exec_gross_ret.append(gross_f / basis)
                cost = r.get("cost_cents")
                if cost is not None:
                    # Net = gross - cost (realized_pnl_cents already nets it, but
                    # recompute from gross/cost so a stale realized field can't lie).
                    exec_net_ret.append((gross_f - float(cost)) / basis)
                    n_costed += 1

    n_signal = len(sig_prob)
    n_directional = len(dir_prob)

    def _mean_or_none(xs: list[float]) -> float | None:
        return float(np.mean(xs)) if xs else None

    # Signal metrics.
    brier: float | None = None
    ll: float | None = None
    ece: float | None = None
    brier_lo: float | None = None
    brier_hi: float | None = None
    if n_signal > 0:
        sp = np.asarray(sig_prob, dtype=float)
        so = np.asarray(sig_out, dtype=float)
        brier = brier_score(so, sp)
        ll = log_loss(so, sp)
        # float() coerces np.float64 → native float: ECE leaks np.float64 (its
        # ece/n is unwrapped), which psycopg2 cannot adapt (it renders as a
        # literal ``np.float64(..)`` → a SQL error). Caught by the real-PG test.
        ece = float(expected_calibration_error(so, sp, n_bins=config.n_bins))
        brier_lo, brier_hi = bootstrap_brier_ci(
            so,
            sp,
            bootstrap_n=config.bootstrap_n,
            seed=config.bootstrap_seed,
            confidence=config.confidence,
        )

    # Directional skill (rank IC + hit-rate) — side_known subset only.
    ic: float | None = None
    ic_lo: float | None = None
    ic_hi: float | None = None
    hit: float | None = None
    if n_directional >= 1:
        dp = np.asarray(dir_prob, dtype=float)
        do = np.asarray(dir_out, dtype=float)
        ic = rank_ic(dp, do)
        if ic is not None:
            ic_lo, ic_hi = bootstrap_rank_ic_ci(
                dp,
                do,
                bootstrap_n=config.bootstrap_n,
                seed=config.bootstrap_seed,
                confidence=config.confidence,
            )
        # Hit-rate: model picked the right side (prob>0.5 ⇔ outcome).
        hit = float(np.mean((dp > 0.5).astype(float) == do))

    signal = CohortMetrics(
        n=n_signal,
        brier=brier,
        brier_ci_low=brier_lo,
        brier_ci_high=brier_hi,
        log_loss=ll,
        ece=ece,
        rank_ic=ic,
        rank_ic_ci_low=ic_lo,
        rank_ic_ci_high=ic_hi,
        hit_rate=hit,
        edge_vs_market=_mean_or_none(edges),
        n_directional=n_directional,
    )

    executed = CohortMetrics(
        n=n_executed,
        hit_rate=_mean_or_none(exec_win),
        # Gross is over all filled rows with an entry basis; NET only over the
        # cost-known subset (NULL cost is never zero-costed). None ⇒ no costed rows.
        realized_return_gross=_mean_or_none(exec_gross_ret),
        realized_return_net=_mean_or_none(exec_net_ret) if exec_net_ret else None,
        n_costed=n_costed,
    )

    health = {
        "n_signal": n_signal,
        "n_executed": n_executed,
        "n_directional": n_directional,
        "n_costed": n_costed,
        # Honesty flag: when no filled row carries a cost, the realized-return
        # series is GROSS, not net (panel: report gross labelled, never net-of-zero).
        "realized_return_is_gross": n_costed == 0,
        "signal_executed_coincide": n_signal == n_executed,
    }

    return ScoreboardResult(
        model_id=model_id,
        model_version=model_version,
        domain=domain,
        horizon_bucket=config.horizon_bucket,
        window_days=config.window_days,
        computed_at=computed_at,
        window_anchor=window_anchor,
        metric_kind=metric_kind,
        signal=signal,
        executed=executed,
        health=health,
    )


def sidecar_record(result: ScoreboardResult) -> dict[str, Any]:
    """The portal-parseable JSONL line for ``data/<domain>/rolling_ic.jsonl``.

    The portal reader (``/api/portal/rolling-ic``) consumes ONLY ``computed_at``
    + ``rank_ic`` — verified against ``portal_routes.py`` (it reads
    ``row['rank_ic']`` + the timestamp and ignores every other key). Emitting
    this shape flips the domain from ``not_tracked`` to live with no portal
    change.

    Metric labelling (panel review #1118, finding (c) — never let a bare CI be
    misread as a different metric's CI):

    * ``rank_ic`` is the SIGNAL rank IC (the genuine binary signal IC; the
      plotted headline). ``ci_low``/``ci_high`` band THAT line and are now
      explicitly tagged ``ci_metric='rank_ic'`` so they can never be mistaken
      for the Brier CI. (Kept for forward-compat: a future portal bands the
      plotted line with them.)
    * ``metric_kind`` names the AUTHORITATIVE scoring metric persisted to PG
      (Brier for a binary domain) — a *different field describing a different
      thing*, now disjoint from the CI label, so there is no
      ``metric_kind=brier`` ⇒ ``ci_low=brier-CI`` trap.
    * Every CI also travels under its metric-prefixed name (``rank_ic_ci_*`` /
      ``brier_ci_*``) so each is unambiguous standalone.
    """
    s = result.signal
    return {
        "computed_at": result.computed_at.isoformat(),
        "rank_ic": s.rank_ic,
        "n_observations": s.n,
        "brier": s.brier,
        "ece": s.ece,
        # Bare CI bands the plotted rank_ic line — LABELLED so it is never read
        # as the Brier CI (the ``metric_kind`` confusion finding (c) fixed).
        "ci_low": s.rank_ic_ci_low,
        "ci_high": s.rank_ic_ci_high,
        "ci_metric": "rank_ic",
        # Every CI also under its metric-prefixed name — unambiguous standalone.
        "rank_ic_ci_low": s.rank_ic_ci_low,
        "rank_ic_ci_high": s.rank_ic_ci_high,
        "brier_ci_low": s.brier_ci_low,
        "brier_ci_high": s.brier_ci_high,
        # metric_kind = the AUTHORITATIVE PG scoring metric (Brier), NOT the CI label.
        "metric_kind": result.metric_kind,
        "model_id": result.model_id,
        "model_version": result.model_version,
    }


# ── Scalar-bracket (crypto/weather) event-level compute (ADR-021 PR-3) ──────


@dataclass(frozen=True)
class ScalarBracketResult:
    """Event-level quality for one ``(model_id, model_version, domain)`` over a
    scalar-bracket (crypto/weather) cohort. ``metric_kind='rps'``; the headline is
    the mean per-event RPS (LOWER is better). Per-bracket Brier/ECE are carried as
    a calibration DIAGNOSTIC only (panel: never the headline for a partition)."""

    model_id: str
    model_version: int
    domain: str
    horizon_bucket: str
    window_days: int
    computed_at: datetime
    # Idempotency anchor = MAX settled_at of the scored window (see ScoreboardResult).
    window_anchor: datetime | None
    metric_kind: str  # 'rps'
    n_events: int  # complete partitions scored (the RPS denominator — honest N)
    n_brackets: int  # bracket rows across the scored events (diagnostic denom)
    rps: float | None  # mean per-event RPS, lower=better
    rps_ci_low: float | None
    rps_ci_high: float | None
    top1_hit_rate: float | None  # mean per-event argmax accuracy
    top1_baseline: float | None  # mean 1/M — the no-skill floor (read top1 vs this)
    brier: float | None  # per-bracket Brier — DIAGNOSTIC, not headline
    ece: float | None
    health: dict[str, Any] = field(default_factory=dict)
    # Market-relative sidecar (migration 049, S3): the MARKET-IMPLIED ladder
    # (market_price_cents/100 per bracket, normalized like the model's vector)
    # scored with the SAME RPS primitive over the market-ELIGIBLE subset of the
    # scored events, and the PAIRED per-event skill mean(market_rps − model_rps)
    # (positive = model beats the market; RPS is lower-is-better). NULL when no
    # eligible events — never a fabricated 0. Provenance of why this is the
    # headline question (S1 skill map, live gmk, n=384 side-reconstructed settled
    # v16b contracts): skill vs the Kalshi mid = +0.017 overall, +0.105 with
    # 80.6% hit in the MID band |market_prob−0.5| ∈ [0.15,0.35] (n=103), ~zero
    # near-money (<0.15), NEGATIVE (−0.065) far-OTM (>0.35).
    market_rps: float | None = None
    rps_skill: float | None = None
    n_market_events: int = 0  # market-eligible events the baseline was scored on

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "domain": self.domain,
            "horizon_bucket": self.horizon_bucket,
            "window_days": self.window_days,
            "computed_at": self.computed_at.isoformat(),
            "window_anchor": self.window_anchor.isoformat() if self.window_anchor else None,
            "metric_kind": self.metric_kind,
            "n_events": self.n_events,
            "n_brackets": self.n_brackets,
            "rps": self.rps,
            "rps_ci_low": self.rps_ci_low,
            "rps_ci_high": self.rps_ci_high,
            "top1_hit_rate": self.top1_hit_rate,
            "top1_baseline": self.top1_baseline,
            "brier": self.brier,
            "ece": self.ece,
            "market_rps": self.market_rps,
            "rps_skill": self.rps_skill,
            "n_market_events": self.n_market_events,
            "health": dict(self.health),
        }


def _bracket_sort_key(row: dict[str, Any]) -> float:
    """Ascending price-axis sort key for a bracket row.

    A scalar partition is ``less`` (bottom tail, floor NULL) < ``between
    [floor,cap]`` (ordered by floor) < ``greater`` (top tail, floor = the highest
    strike). Sorting by ``floor_strike`` with NULL→−inf places the ``less`` tail
    first; ``greater``'s real floor is ≥ every ``between`` floor so it lands last.
    """
    floor = row.get("floor_strike")
    if floor is None:
        return float("-inf")
    try:
        return float(floor)
    except (TypeError, ValueError):
        return float("-inf")


def _scalar_event_id(row: dict[str, Any]) -> str | None:
    """The partition key for a bracket row: explicit column if stamped, else
    derived from the contract id via the shared classifier."""
    eid = row.get("scalar_bracket_event_id")
    if eid:
        return str(eid)
    cid = row.get("contract_id")
    if not cid:
        return None
    try:
        from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

        return scalar_bracket_event_id(str(cid))
    except Exception:  # pragma: no cover - classifier import/parse guard
        return None


def compute_scalar_bracket_scoreboard(
    rows: Sequence[dict[str, Any]],
    *,
    model_id: str,
    model_version: int,
    domain: str,
    config: ScoreboardConfig,
    computed_at: datetime | None = None,
) -> ScalarBracketResult:
    """Event-level RPS scoreboard for a scalar-bracket cohort (pure, DB-free).

    Each input row is a settled BRACKET prediction carrying: ``contract_id``,
    ``predicted_prob``, ``outcome`` (did THIS bracket settle YES), ``floor_strike``
    /``cap_strike`` (price axis + ordering), ``predicted_at`` (decision-time
    dedup), and optionally ``scalar_bracket_event_id``.

    Pipeline (every step is a panel "would-make-it-wrong" guardrail):
      1. **Group** rows by scalar-bracket event id.
      2. **Dedup to the decision-time snapshot**: ``record_prediction`` fires every
         scan, so keep ONE row per bracket — the EARLIEST ``predicted_at`` (the
         decision the position was opened on), not the latest scan.
      3. **Completeness gate**: drop the event unless every bracket is settled
         (``outcome`` non-NULL), M ≥ 2, and EXACTLY ONE bracket settled YES (a
         valid mutually-exclusive partition). Incomplete/void partitions are
         counted (``n_incomplete_events``), never scored.
      4. **Order** brackets ascending by price (`_bracket_sort_key`), normalize the
         probability vector, and compute per-event **RPS** + **top-1 hit** + the
         ``1/M`` baseline.
      5. **Market baseline sidecar** (migration 049, S3): for each MODEL-scored
         event, ALSO score the MARKET's ladder — ``market_price_cents / 100`` per
         bracket, in the same price order, normalized across the partition by the
         same defensive Σp division inside ``ranked_probability_score`` (the
         market ladder sums to ~1 exactly like the model's). An event is
         market-INELIGIBLE when any bracket carries a NULL ``market_price_cents``
         or the exact-50 paper placeholder (S1 measured 4.9% of live rows) —
         ineligibility skips the event in the MARKET computation only (counted in
         ``health['n_market_ineligible_events']``); the model RPS is scored
         exactly as before. The baseline is a sidecar, never a filter.
      6. **Aggregate** across events: mean RPS (the headline, lower=better) with a
         bootstrap CI resampled OVER EVENTS (not bracket rows — they are not
         independent), mean top-1 hit vs mean baseline, a per-bracket Brier/ECE
         DIAGNOSTIC over all scored brackets, plus ``market_rps`` (mean market
         RPS over the eligible subset) and ``rps_skill`` — the PAIRED per-event
         mean of ``market_rps − model_rps`` over that same eligible subset
         (positive = model beats the market, since RPS is lower-is-better; paired
         so a composition difference between the eligible subset and the full
         cohort can never masquerade as skill).

    EVIDENCE BASIS for the market-relative sidecar (S1 skill map, live gmk,
    n=384 side-reconstructed settled v16b contracts): v16b skill vs the Kalshi
    mid = +0.017 overall; +0.105 with 80.6% hit in the MID band
    |market_prob − 0.5| ∈ [0.15, 0.35] (n=103); ~zero near-money (<0.15);
    NEGATIVE (−0.065) far-OTM (>0.35). Raw RPS alone cannot answer "does the
    model beat the market?" — this sidecar makes the scoreboard answer it
    natively.

    KNOWN LIMITATION — measured, not silent (panel review 2026-06-28): step (3)
    drops any event with a NULL-``outcome`` bracket. A bracket that never receives
    a settlement (voided / cancelled / expired-without-resolve) keeps its event
    perpetually incomplete, so that event is EXCLUDED from the RPS FOREVER — a
    non-random exclusion (never-resolving partitions may differ systematically
    from clean ones). It is not hidden: ``health['n_incomplete_events']`` counts
    every dropped partition so a rising exclusion rate is measurable (the
    subscriber logs it and the sidecar surfaces it). Expiry-based void handling
    (settling an unresolved leg lost at expiry so the partition can complete) is a
    tracked follow-up, deliberately NOT built here.
    """
    computed_at = computed_at or datetime.now(UTC)
    # Idempotency anchor over the WHOLE input window (the latest settlement
    # reflected); open brackets of incomplete events carry NULL settled_at and
    # are ignored. A genuinely-new partition resolution advances it; a replay over
    # the same ledger state reproduces it.
    window_anchor = _max_settled_at(rows)

    events: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        eid = _scalar_event_id(r)
        if eid is None:
            continue
        events.setdefault(eid, []).append(r)

    per_event_rps: list[float] = []
    per_event_hit: list[float] = []
    per_event_baseline: list[float] = []
    per_event_market_rps: list[float] = []  # market-baseline RPS, eligible events only
    per_event_skill: list[float] = []  # PAIRED market_rps − model_rps, same events
    diag_prob: list[float] = []  # per-bracket P, for the Brier/ECE diagnostic
    diag_out: list[float] = []
    scored_eids: list[str] = []  # event ids that scored complete (subscriber dedup)
    n_incomplete = 0
    n_uncalibrated = 0  # complete partitions dropped because Σp is not ~1 (P0b firewall)
    n_brackets_scored = 0
    n_market_ineligible = 0  # model-scored events excluded from the market baseline

    for _eid, erows in events.items():
        # (2) dedup to decision-time: one row per bracket (contract_id), earliest
        # predicted_at. A None predicted_at sorts last so a stamped row wins.
        by_bracket: dict[str, dict[str, Any]] = {}
        for r in erows:
            cid = str(r.get("contract_id") or "")
            if not cid:
                continue
            cur = by_bracket.get(cid)
            if cur is None or _earlier(r.get("predicted_at"), cur.get("predicted_at")):
                by_bracket[cid] = r
        brows = list(by_bracket.values())

        # (3) completeness gate.
        outcomes = [_to_bool(b.get("outcome")) for b in brows]
        n_yes = sum(1 for o in outcomes if o)
        if len(brows) < 2 or any(o is None for o in outcomes) or n_yes != 1:
            n_incomplete += 1
            continue
        if any(b.get("predicted_prob") is None for b in brows):
            n_incomplete += 1
            continue

        # (3b) partition-sum firewall (P0b): a mutually-exclusive partition's YES
        # probabilities must sum to ~1. ``ranked_probability_score`` renormalizes
        # internally (``p / total``), so a Σp=1.55 partition would be silently
        # rescaled into a fake distribution and score a NUMBER that is not a real
        # RPS. Drop it (counted, never scored, never renormalized) — the honest
        # move under ADR-021. Tracked SEPARATELY from ``n_incomplete`` so a rising
        # un-calibrated rate is distinguishable from a rising void/incomplete rate.
        part_probs = np.asarray([float(b["predicted_prob"]) for b in brows], dtype=float)
        if not partition_sum_coherent(part_probs):
            n_uncalibrated += 1
            continue

        # (4) order by price, score.
        brows.sort(key=_bracket_sort_key)
        probs = np.asarray([float(b["predicted_prob"]) for b in brows], dtype=float)
        realized_idx = next(i for i, b in enumerate(brows) if _to_bool(b.get("outcome")))
        rps = ranked_probability_score(probs, realized_idx)
        hit = top1_hit(probs, realized_idx)
        if rps is None or hit is None:
            n_incomplete += 1
            continue
        per_event_rps.append(rps)
        per_event_hit.append(hit)
        per_event_baseline.append(1.0 / len(brows))
        scored_eids.append(_eid)
        n_brackets_scored += len(brows)
        for i, b in enumerate(brows):
            diag_prob.append(float(b["predicted_prob"]))
            diag_out.append(1.0 if i == realized_idx else 0.0)

        # (5) market baseline sidecar (migration 049, S3): score the MARKET's
        # ladder for this SAME event with the SAME primitive. The eligibility
        # gate skips the event in the market computation only — the model RPS
        # above is already recorded, unconditionally.
        market_rps_event = _market_rps_for_event(brows, realized_idx)
        if market_rps_event is None:
            n_market_ineligible += 1
        else:
            per_event_market_rps.append(market_rps_event)
            per_event_skill.append(market_rps_event - rps)

    n_events = len(per_event_rps)
    rps_mean = float(np.mean(per_event_rps)) if per_event_rps else None
    rps_lo, rps_hi = (
        bootstrap_mean_ci(
            np.asarray(per_event_rps, dtype=float),
            bootstrap_n=config.bootstrap_n,
            seed=config.bootstrap_seed,
            confidence=config.confidence,
        )
        if n_events >= 2
        else (None, None)
    )
    top1 = float(np.mean(per_event_hit)) if per_event_hit else None
    baseline = float(np.mean(per_event_baseline)) if per_event_baseline else None
    # Market-relative aggregates (eligible subset only; NULL when empty — never a
    # fabricated 0). rps_skill is the PAIRED per-event mean, so it compares the
    # model and the market on the SAME events.
    n_market_events = len(per_event_market_rps)
    market_rps_mean = float(np.mean(per_event_market_rps)) if per_event_market_rps else None
    rps_skill_mean = float(np.mean(per_event_skill)) if per_event_skill else None
    brier_diag: float | None = None
    ece_diag: float | None = None
    if diag_prob:
        dp = np.asarray(diag_prob, dtype=float)
        do = np.asarray(diag_out, dtype=float)
        brier_diag = brier_score(do, dp)
        ece_diag = float(expected_calibration_error(do, dp, n_bins=config.n_bins))

    health = {
        "n_events": n_events,
        "n_incomplete_events": n_incomplete,
        # Complete partitions dropped by the Σp≈1 firewall (P0b) — the crypto model
        # emits per-bracket probabilities that don't sum to 1 (an un-normalized
        # partition), so scoring them would renormalize a distribution the model
        # never emitted. Surfaced so the un-calibrated rate drives the model-side
        # normalization fix, and is not mistaken for void/incomplete exclusions.
        "n_uncalibrated_events": n_uncalibrated,
        "n_brackets_scored": n_brackets_scored,
        # Market-baseline eligibility (migration 049): model-scored events whose
        # partition carried a NULL or exact-50-placeholder market price on any
        # bracket — excluded from the MARKET computation only, still scored for
        # the model. Counted so a rising ineligibility rate is measurable.
        "n_market_events": n_market_events,
        "n_market_ineligible_events": n_market_ineligible,
        "window_days": config.window_days,
        # Honesty: per-bracket Brier is a DIAGNOSTIC here, never the headline; the
        # headline is RPS over n_events. Surfaced so a reader can't mistake the
        # deceptively-low partition Brier for skill.
        "brier_is_diagnostic_only": True,
        # The events that scored complete this run — the subscriber uses this to
        # dedup the per-event recompute trigger (every bracket of an event settles
        # ~together; without this the panel re-scores the same completed event
        # once per co-settling bracket). Order = grouping/iteration order.
        "scored_event_ids": tuple(scored_eids),
    }
    return ScalarBracketResult(
        model_id=model_id,
        model_version=model_version,
        domain=domain,
        horizon_bucket=config.horizon_bucket,
        window_days=config.window_days,
        computed_at=computed_at,
        window_anchor=window_anchor,
        metric_kind="rps",
        n_events=n_events,
        n_brackets=n_brackets_scored,
        rps=rps_mean,
        rps_ci_low=rps_lo,
        rps_ci_high=rps_hi,
        top1_hit_rate=top1,
        top1_baseline=baseline,
        brier=brier_diag,
        ece=ece_diag,
        health=health,
        market_rps=market_rps_mean,
        rps_skill=rps_skill_mean,
        n_market_events=n_market_events,
    )


# The exact-50 market price is the PAPER-DAEMON PLACEHOLDER, not a real quote
# (S1 skill map, live gmk: 4.9% of the n=384 side-reconstructed settled v16b
# rows carried it). A ladder containing it is not the market's opinion, so the
# whole EVENT is ineligible for the market baseline.
#: RETIRED 2026-08-02. The paper daemon wrote 50c when it had no quote, and two
#: code paths screened that VALUE to infer "unknown". Both now rely on NULL, which
#: is what the writers actually emit (`MARKET_PRICE_UNKNOWN_KEY`), so screening on
#: 50 only voided events containing a legitimate coin-flip bracket. Kept as a named
#: constant because the quarantine tooling and its runbook still refer to the value,
#: and because a bare 50.0 in a future diff should be recognisable as this.
_PLACEHOLDER_MARKET_CENTS = 50.0


def canonical_market_p_yes_cents(row: dict[str, Any]) -> float | None:
    """``market_price_cents`` re-expressed as P(YES) in cents, or ``None``.

    ``market_price_cents`` is the TRADED-SIDE price, not P(YES). ``directional.py``
    prices a YES entry at the ask (a P(YES) proxy) but a NO entry at ``100 - bid``
    — the cost of NO, i.e. a P(NO) proxy. ``alpha_event_ledger.record_prediction``
    stores that side-native value verbatim, so every NO row is the COMPLEMENT of
    the probability a P(YES) reader expects.

    That storage is correct for what it is: the executed block uses the same
    column as the fill COST BASIS (``gross_pnl / entry``), and for a NO fill the
    basis genuinely is ``100 - bid``. So the writer is right and the PROBABILITY
    readers have to convert — which is what this function is for. Do not "fix"
    this by canonicalizing at the write site; that would silently corrupt the
    cost basis and split the ledger into two conventions.

    Measured on live gmk (2026-07-31): 1,046,023 settled crypto rows are NO-side
    vs 8,072 YES-side, so this conversion moves ~99% of the crypto ledger.
    Recomputing the crypto market baseline with it moved ``rps_skill`` from
    -0.2226 to -0.1772 (n=130 events) — the sign and significance are unchanged,
    but the magnitude was wrong by ~20%.

    This mirrors the model-side fix: ADR-021 #24 snapshots ``forecast_prob``
    BEFORE ``model_prob = 1 - model_prob`` for exactly the same reason. That fix
    corrected the model half of the comparison and left the market half inverted.

    CAVEAT — this is a SIGNAL-SIDE touch price, not a mid. A YES row stores the
    ask; a NO row stores ``100 - bid``, so complementing it recovers the BID. The
    canonical ladder is therefore a mix of asks (YES rows) and bids (NO rows), and
    with ~99% of crypto rows NO-side it is effectively a bid ladder. Mid is NOT
    recoverable — only one side of the touch was ever persisted per row. The
    direction of that bias is worth stating: RPS is a proper scoring rule, so
    pricing the market at the bid rather than the mid can only make the MARKET
    look worse. Any model-vs-market skill from this path is therefore an
    OPTIMISTIC bound on the model. Snapshotting both touch sides is a follow-up.

    FAILS CLOSED. Returns ``None`` when the value is missing, non-numeric, out of
    range, or when ``side`` is absent or unrecognized — a missing ``side`` means
    the polarity is UNKNOWN, not that it is canonical. Treating unknown as
    canonical would let a future query that drops ``side`` from its projection
    silently reinstate the inversion across ~99% of the ledger while every test
    stayed green, which is exactly how this bug survived the first time. Callers
    already treat ``None`` as market-ineligible.
    """
    raw = row.get("market_price_cents")
    if raw is None:
        return None
    try:
        cents = float(raw)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(cents):
        return None
    # NOTE: the 50c paper-daemon placeholder is deliberately NOT screened here.
    # It is a crypto-specific sentinel, and this helper also serves the BINARY
    # domains where 50c is a perfectly legitimate market price. Screening it in
    # the shared converter would silently drop real binary quotes from
    # `edge_vs_market`. The crypto caller screens it, on the RAW value.
    side = row.get("side")
    if side is None:
        return None
    normalized = str(side).strip().lower()
    if normalized == "no":
        cents = 100.0 - cents
    elif normalized != "yes":
        return None  # unrecognized token: unknown polarity, not YES
    if not (0.0 <= cents <= 100.0):
        return None  # outside [0,100] is corrupt data, not a probability
    return cents


def _market_rps_for_event(brows: Sequence[dict[str, Any]], realized_idx: int) -> float | None:
    """Market-baseline RPS for ONE already-model-scored event, or ``None`` if the
    event is market-ineligible.

    ``brows`` is the deduped bracket list ALREADY sorted ascending by price (the
    same order the model vector was scored in). The market ladder is
    ``market_price_cents / 100`` per bracket; ``ranked_probability_score``
    normalizes it by Σp exactly as it normalized the model's vector, so a Kalshi
    ladder summing to ~100¢ (the event partition enforces this) is treated
    identically to the model's ~1-sum probability vector.

    Ineligible (→ ``None``; the caller counts it and the MODEL score is
    unaffected — the baseline is a sidecar, never a filter):
      * any bracket with NULL / non-numeric ``market_price_cents``;
      * any bracket at exactly 50¢ — the paper placeholder (S1: 4.9% of live
        rows), which is a daemon artifact, not a market opinion;
      * a degenerate market vector (``ranked_probability_score`` returns None,
        e.g. non-positive total mass).
    """
    market_probs: list[float] = []
    for b in brows:
        # NO VALUE-BASED PLACEHOLDER SCREEN. This used to void the whole event if any
        # bracket sat at exactly 50c, because 50 was what the paper daemon wrote when
        # it had no quote. That guard was right then and is actively harmful now:
        #
        #   * ABSENCE IS NOW NULL. The writers declare an unknown quote explicitly
        #     (`MARKET_PRICE_UNKNOWN_KEY` -> NULL, pinned by test) and the historical
        #     fabrications were quarantined. Measured on live gmk 2026-08-02:
        #     1,227,172 rows carry NULL, and exactly 487 non-quarantined rows sit at
        #     50c — the genuine 50c quotes the quarantine deliberately preserved.
        #     Every fabricated 50 is already gone; the screen has nothing left to
        #     catch.
        #   * 50c IS A REAL PRICE, and the likeliest one. It is a coin-flip bracket —
        #     precisely the near-the-money strike a market quotes most tightly. Now
        #     that real two-sided touches are recorded, this screen would void a
        #     growing share of exactly the best-quoted events.
        #
        # The honest encoding of "no quote" is NULL, and the loop below already
        # returns None on it (via `canonical_market_p_yes_cents`). Screening a VALUE
        # to infer a MEANING is the weaker test; it was a stand-in for a marker that
        # now exists.
        # Canonical P(YES): a NO-side row stores 100 - bid, the cost of NO.
        # Feeding that straight in inverts the bracket. See
        # `canonical_market_p_yes_cents`.
        cents = canonical_market_p_yes_cents(b)
        if cents is None:
            return None
        market_probs.append(cents / 100.0)
    return ranked_probability_score(np.asarray(market_probs, dtype=float), realized_idx)


def _earlier(a: Any, b: Any) -> bool:
    """True if timestamp ``a`` is strictly earlier than ``b`` (None sorts last, so
    a real ``a`` beats a None ``b``; two Nones → keep the incumbent)."""
    if a is None:
        return False
    if b is None:
        return True
    try:
        return bool(a < b)
    except TypeError:
        return False


def _dedupe_earliest_per_contract(
    rows: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse paper-daemon re-emissions to ONE settled row per contract.

    Every paper daemon re-emits the SAME persistent opportunity each ~30-60s scan
    cycle, and ``AlphaEventLedger.record_prediction`` mints a FRESH ledger row each
    time (a new ``prediction_id`` + a new ``predicted_at``; the natural key includes
    ``predicted_at`` so it never collides). One held bet therefore leaves many
    settled rows for ONE ``contract_id`` (observed on gmk: a crypto bracket with 85,
    an mlb contract with 13). The binary scoreboard read counted each as an
    independent observation, which INFLATED ``n``, faked a falsely-tight bootstrap
    CI, and FROZE the metric: every duplicate carries the same prob+outcome, so the
    cohort has zero prediction variance (``rank_ic`` NULL, a stuck Brier) — poisoning
    the very measurement ADR-021 exists to make falsifiable.

    Keep exactly ONE row per ``contract_id`` — the EARLIEST ``predicted_at``, the
    decision-time forecast the position was actually opened on. Earliest (not the
    latest pre-settlement re-score) is deterministic and restart-robust: it does not
    drift as the daemon re-scores a still-open bet, and a 24h replay reproduces the
    same choice. The binary metric is computed over the WHOLE
    ``(model, version, domain, window)`` cohort (``compute_scoreboard`` never slices
    by ``horizon_bucket``/``regime_id``), so one row per contract is exactly one
    settled prediction per held position. A row with no ``contract_id`` (defensive —
    real ledger rows always carry one) passes through unchanged so it can never be
    silently merged into another. The crypto scalar path has its own equivalent
    inside ``compute_scalar_bracket_scoreboard`` (earliest-per-bracket-per-event).
    """
    by_contract: dict[str, dict[str, Any]] = {}
    passthrough: list[dict[str, Any]] = []
    for r in rows:
        cid = r.get("contract_id")
        if not cid:
            passthrough.append(r)
            continue
        cid = str(cid)
        cur = by_contract.get(cid)
        if cur is None or _earlier(r.get("predicted_at"), cur.get("predicted_at")):
            by_contract[cid] = r
    return [*by_contract.values(), *passthrough]


def scalar_bracket_sidecar_record(result: ScalarBracketResult) -> dict[str, Any]:
    """Portal-parseable JSONL line for a scalar-bracket (RPS) domain.

    Unlike the binary sidecar, the headline is **RPS (lower is better)**, NOT
    rank_ic. The portal must render this on its own axis — a Brier/IC-shaped plot
    of an RPS series would mislead (panel guardrail). ``metric_kind='rps'`` tells
    the reader which axis to use. ``rps`` is the plotted value; ``ci_low/ci_high``
    band it and are labelled ``ci_metric='rps'``. The legacy ``rank_ic`` key is
    deliberately ``None`` for crypto so a portal that still keys on it shows
    "no IC" (honest) rather than a fabricated number.

    KNOWN LIMITATION — measured, not silent (panel review 2026-06-28): the RPS
    headline reflects ONLY cleanly-settled partitions. A bracket that never
    receives a settlement (a voided / cancelled / expired-without-resolve leg)
    keeps ``outcome`` NULL forever, so the completeness gate drops its event
    PERPETUALLY — a NON-RANDOM exclusion (the never-resolving events may differ
    systematically from the clean ones). That exclusion is not hidden: it is
    surfaced here as ``n_incomplete_events`` (the count of dropped partitions in
    the scored window) so a rising void-exclusion rate is visible on the portal.
    Expiry-based void handling (marking an unresolved leg lost at expiry so the
    partition can complete) is a tracked follow-up, deliberately NOT built here.
    """
    return {
        "computed_at": result.computed_at.isoformat(),
        "metric_kind": "rps",
        "rps": result.rps,
        "ci_low": result.rps_ci_low,
        "ci_high": result.rps_ci_high,
        "ci_metric": "rps",
        "rps_ci_low": result.rps_ci_low,
        "rps_ci_high": result.rps_ci_high,
        "n_observations": result.n_events,  # EVENTS, not bracket rows
        "n_events": result.n_events,
        "n_brackets": result.n_brackets,
        # Void-exclusion visibility (panel review): partitions dropped as
        # incomplete in this window. A perpetually-open (never-settled) leg keeps
        # its event excluded; this counter makes that exclusion measurable.
        "n_incomplete_events": result.health.get("n_incomplete_events"),
        "top1_hit_rate": result.top1_hit_rate,
        "top1_baseline": result.top1_baseline,
        "brier": result.brier,  # per-bracket DIAGNOSTIC
        "ece": result.ece,
        # Market-relative sidecar (migration 049, S3): the MARKET ladder's mean
        # RPS over the market-eligible subset of the scored events, and the
        # PAIRED skill mean(market_rps − model_rps) (positive = model beats the
        # market; both lower-is-better). NULL when no eligible events. The
        # portal rolling-ic reader constructs its own series dicts from named
        # keys, so these extra fields are inert there until a widget reads them.
        "market_rps": result.market_rps,
        "rps_skill": result.rps_skill,
        "n_market_events": result.n_market_events,
        "rank_ic": None,  # not meaningful for a scalar partition (see docstring)
        "model_id": result.model_id,
        "model_version": result.model_version,
    }


# ── Subscriber (DB I/O + bus glue) ─────────────────────────────────────────


# Re-emission dedup is pushed DOWN to SQL (task #55, perf follow-up to #1133):
# the inner ``DISTINCT ON (contract_id) ... ORDER BY contract_id, predicted_at ASC``
# keeps the EARLIEST (decision-time) ``predicted_at`` row per contract IN POSTGRES,
# so a held bet's many paper-daemon re-emissions (observed on gmk: a crypto bracket
# with 85 settled rows for ONE contract) no longer all stream into the process —
# only one row per contract is returned. The OUTER query re-imposes the
# chronological ``settled_at`` order ``compute_scoreboard`` expects. ``NULLS LAST``
# is implicit for ``ASC``, matching the Python ``_earlier`` rule (a real
# predicted_at beats a NULL), so a NULL-predicted_at row only wins if ALL rows for
# that contract are NULL. The Python ``_dedupe_earliest_per_contract`` backstop is
# STILL run in ``_on_settlement`` (it is idempotent over already-deduped rows) so
# the in-memory unit FakeDbs — which return every row and substring-match the query
# instead of executing it — keep deduping; the substring ``FROM alpha_event_ledger``
# is preserved so those fakes still match.
# Per-domain ticker-prefix INCLUSION guard for the binary Brier series (values are
# tuples — ``str.startswith`` accepts them natively). Two distinct corruptions it
# blocks, both "different bet class in the same series":
#   * sports (2026-07-12): GAME contracts only — season/franchise futures (Super
#     Bowl, Cup, legacy KXNFL-{YY}-WIN) are predicted months out; blending them
#     into the game model's Brier/IC corrupts the series the promotion gates read.
#   * economics (WS-3): threshold strikes only — KXFEDDECISION is a mutually-
#     exclusive PARTITION (exactly one of hold/cut/hike settles YES), and
#     binary-scoring a partition's legs as independent rows is the shape error
#     the RECORD_ONLY deferral existed to prevent. Its interim exclusion here is
#     what makes the binary-strikes series honest; a per-prefix shape router
#     (RPS for the partition) can lift it later.
# Rows excluded by this guard are counted into the result's health dict, never
# silently dropped.
_BINARY_GAME_TICKER_PREFIXES: dict[str, tuple[str, ...]] = {
    "nfl": ("KXNFLGAME-",),
    "mlb": ("KXMLBGAME-",),
    "nhl": ("KXNHLGAME-",),
    "economics": ("KXGDP-", "KXCPI-", "KXPAYROLLS-", "KXRATECUTCOUNT-"),
}

# Series epoch: the earliest ``predicted_at`` a domain's ledger rows carry a
# trustworthy ``predicted_prob``. Before #1161 (merged 2026-06-30, the ADR-021 #24
# forecast-not-bet-confidence fix) the recorded prob was the POST-flip traded-side
# ``model_prob`` — on a side='no' row that is P(NO) against a YES-space ``outcome``,
# i.e. inverted. Measured on gmk 2026-08-05: economics NO-rows predicted 06-30 are
# 269/286 above 0.5 (the flipped signature); 07-01 onward are 0/296. Launching the
# series over the mixed history would ship a Brier dominated by pre-fix inversion,
# so scoring starts where the recorded forecast became a calibrated P(YES).
# Excluded rows are counted into health, never silently dropped. Rows with no
# usable ``predicted_at`` are excluded too (fail-closed: cannot prove post-epoch).
_SERIES_EPOCH: dict[str, datetime] = {
    "economics": datetime(2026, 7, 1, tzinfo=UTC),
}

# Epoch parameter for domains with no series epoch — a floor every real row
# clears. The epoch MUST also be applied in SQL (panel F5): ``_LEDGER_SELECT``'s
# ``DISTINCT ON (contract_id) ... ORDER BY predicted_at ASC`` picks each
# contract's EARLIEST row, so a contract with both a pre-epoch and a post-epoch
# row (8 live economics contracts on 2026-08-06) would surface its corrupt
# earliest row and then be dropped whole by the Python guard — losing the clean
# row. Filtering before the DISTINCT keeps the earliest POST-epoch row instead.
# The Python guard below stays as the tested backstop (FakeDbs don't run SQL).
_EPOCH_FLOOR = datetime(1970, 1, 1, tzinfo=UTC)

#: How many SETTLED contracts in this cohort were actually traded.
#:
#: Aggregated per contract with ``bool_or``, never ``SUM``. A contract can carry
#: several ledger rows — one crypto contract was measured with 85 open at once —
#: and ``approval_count`` is a per-row counter, so summing would report a multiple
#: of the decisions actually taken. The only question a gate may ask of this
#: column is boolean: "was this forecast acted on".
#:
#: Deliberately NOT folded into ``_LEDGER_SELECT``. That query's DISTINCT ON takes
#: the earliest row per contract and the approval stamps the earliest OPEN one;
#: those coincide today, but a contract with an earlier already-settled row would
#: hide its own approval. Asking per contract cannot miss it.
_LEDGER_SELECT = (
    "SELECT predicted_prob, outcome, side_known, side, market_price_cents, edge_cents, "
    "gross_pnl_cents, cost_cents, realized_pnl_cents, contract_id, predicted_at, "
    "settled_at, horizon_bucket, contract_acted FROM ("
    "SELECT DISTINCT ON (contract_id) predicted_prob, outcome, side_known, "
    "side, market_price_cents, edge_cents, gross_pnl_cents, cost_cents, realized_pnl_cents, "
    "contract_id, predicted_at, settled_at, horizon_bucket, "
    # Postgres evaluates window functions BEFORE DISTINCT ON, so every row carries
    # the CONTRACT-level answer before the dedup keeps the earliest one. Reading
    # approval_count off the surviving row alone would miss an approval stamped on
    # a later row (the hazard that first argued for a separate query).
    "bool_or(approval_count > 0) OVER (PARTITION BY contract_id) AS contract_acted "
    "FROM alpha_event_ledger "
    "WHERE model_id = %s AND model_version = %s AND domain = %s "
    "AND settled_at IS NOT NULL "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    # migration 052: lookahead-contaminated rows (predicted_at >= game_start,
    # the MLB 07-11/12 burst) are flagged out of measurement without deletion.
    "AND NOT COALESCE(quarantined, FALSE) "
    "AND settled_at >= %s "
    # Series-epoch floor (panel F5): must precede the DISTINCT ON so a
    # straddling contract's earliest POST-epoch row wins (see _EPOCH_FLOOR).
    # NULL-tolerant (panel backfill): a bare >= drops predicted_at-IS-NULL rows
    # for EVERY domain (NULL fails any comparison) — zero such rows exist today
    # (measured 2026-08-06), but NULLs must pass SQL so the PYTHON backstop
    # stays the single NULL authority (it drops them for epoch domains only,
    # COUNTED into health).
    "AND (predicted_at IS NULL OR predicted_at >= %s) "
    "ORDER BY contract_id, predicted_at ASC"
    ") d ORDER BY settled_at ASC"
)

# Distinct binary (model, version, domain) keys with ANY settled row — drives the
# on-demand backfill (``rescore_binary_series``) so a frozen pre-dedup series is
# re-scored even though no new settlement re-triggers ``_on_settlement``.
_DISTINCT_BINARY_KEYS_SELECT = (
    "SELECT DISTINCT model_id, model_version, domain FROM alpha_event_ledger "
    "WHERE domain = ANY(%s) AND settled_at IS NOT NULL "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND NOT COALESCE(quarantined, FALSE)"  # migration 052 (see _LEDGER_SELECT)
)

# Idempotent-on-the-settlement-set longitudinal series (ADR-021 Phase-2 entry
# criterion, migration 041): the natural key carries ``window_anchor`` (= MAX
# settled_at of the scored window) IN PLACE OF ``computed_at``. A genuinely-new
# settlement advances the window's max(settled_at) → a new ``window_anchor`` → a
# NEW row, so the series STILL GROWS one point per genuine new settlement (the
# "longitudinal" plot-over-time behavior — NOT collapsed to one row). A REPLAY
# (PgEventBus 24h restart replay / NOTIFY fan-out) re-scores the SAME settlement
# set → the SAME ``window_anchor`` → ``ON CONFLICT DO UPDATE`` refreshes the
# metrics + ``computed_at`` in place (no duplicate). This kills the
# restart-duplicates-a-point class (the prior ``computed_at``-in-key fragility)
# at the DB level, so a downstream consumer (esp. the Phase-2 promotion gate) no
# longer has to remember to read latest-by-computed_at. ``computed_at`` stays a
# plain column = the wall-clock of the latest compute. (The constraint is
# ``NULLS NOT DISTINCT`` so a NULL regime_id still collides — see migration 041.)
_SERIES_INSERT = (
    "INSERT INTO model_performance_series ("
    "model_id, model_version, domain, horizon_bucket, window_days, regime_id, "
    "n_observations, rank_ic, rank_ic_ci_low, rank_ic_ci_high, "
    "brier, brier_ci_low, brier_ci_high, log_loss, calibration_mae, hit_rate, "
    "edge_vs_market, realized_return_after_costs, metric_kind, low_sample, "
    "window_anchor, computed_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT ON CONSTRAINT model_performance_series_natural_key DO UPDATE SET "
    "n_observations = EXCLUDED.n_observations, "
    "rank_ic = EXCLUDED.rank_ic, "
    "rank_ic_ci_low = EXCLUDED.rank_ic_ci_low, "
    "rank_ic_ci_high = EXCLUDED.rank_ic_ci_high, "
    "brier = EXCLUDED.brier, "
    "brier_ci_low = EXCLUDED.brier_ci_low, "
    "brier_ci_high = EXCLUDED.brier_ci_high, "
    "log_loss = EXCLUDED.log_loss, "
    "calibration_mae = EXCLUDED.calibration_mae, "
    "hit_rate = EXCLUDED.hit_rate, "
    "edge_vs_market = EXCLUDED.edge_vs_market, "
    "realized_return_after_costs = EXCLUDED.realized_return_after_costs, "
    "low_sample = EXCLUDED.low_sample, "
    "computed_at = EXCLUDED.computed_at"
)

# Cheap partition-completeness pre-filter (2026-07-31 memory incident).
#
# ``_SCALAR_LEDGER_SELECT`` reads ~500 events x N brackets and materialises a dict
# per row. The per-event dedup below only memoises COMPLETE events, so every leg of
# a still-incomplete partition ran that full read, computed a scoreboard, and threw
# it away — N-1 wasted 15k-row reads per N-leg bracket event. Millions of short-lived
# dicts fragmented the glibc heap badly enough that four paper traders reached ~11 GB
# RSS each (tracemalloc saw 0.70 GB live against 3.51 GB RSS; malloc_trim reclaimed
# 1.1%, i.e. the pages were not free, just shot through with survivors).
#
# This aggregate is indexed and returns ONE row. It is a strict pre-filter: unsettled
# legs prove the partition is incomplete, which is exactly the case the expensive path
# would have discovered and discarded. It never changes an outcome, only skips
# provably-wasted work.
#: Drop counts that raise an alert: the first, then decades, then every 1000.
#: A sustained stall must report without becoming the flood it warns about.
_DROP_ALERT_AT = frozenset({1, 10, 100})

_EVENT_PARTITION_SETTLED = (
    "SELECT COUNT(*) AS legs, COUNT(settled_at) AS settled "
    "FROM alpha_event_ledger "
    "WHERE event_ticker = %s AND model_id = %s AND model_version = %s AND domain = %s "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND NOT COALESCE(quarantined, FALSE) "
    # Weather ONLY (PR #2014): the unselected-baseline observation rows are
    # ``record_only = TRUE`` under the SAME identity as the decision rows and are
    # not the cohort ``_CRPS_LEDGER_SELECT`` reads, so this gate must count the same
    # population — or one open observation leg would stall a fully-settled decision
    # ladder forever. Scoped by domain because EVERY crypto row is record_only.
    "AND (domain <> 'weather' OR COALESCE(record_only, FALSE) = FALSE)"
)

# Scalar-bracket cohort read. The ledger has no ``scalar_bracket_event_id``
# column (migration 039), but the crypto record path stamps the partition key
# into ``event_ticker`` (= ``scalar_bracket_event_id``), so we alias it back here:
# ``compute_scalar_bracket_scoreboard._scalar_event_id`` reads it directly, and a
# NULL (legacy/unstamped row) falls back to deriving the key from ``contract_id``.
# Bounded by EVENT COUNT (config.scalar_window_events): the inner query picks the
# N most-recently-RESOLVING events (≥1 settled bracket).
#
# The OUTER query deliberately does NOT filter ``settled_at IS NOT NULL`` — it
# pulls EVERY bracket of those events including the still-OPEN ones. A scalar
# partition resolves atomically but its per-bracket settlement events arrive on
# the bus one-by-one; if we read only the settled subset, a partition with 2 of N
# brackets resolved (one of them YES) would look like a complete 2-bracket
# partition and score PREMATURELY. Including the open rows (outcome NULL) lets the
# completeness gate (``compute_scalar_bracket_scoreboard`` drops any event with an
# ``outcome IS NULL`` bracket) wait until the WHOLE partition is settled.
_SCALAR_LEDGER_SELECT = (
    "SELECT predicted_prob, outcome, contract_id, floor_strike, cap_strike, "
    "strike_type, predicted_at, settled_at, horizon_bucket, side, market_price_cents, "
    "approval_count, event_ticker AS scalar_bracket_event_id "
    "FROM alpha_event_ledger "
    "WHERE model_id = %s AND model_version = %s AND domain = %s "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND NOT COALESCE(quarantined, FALSE) "  # migration 052 (see _LEDGER_SELECT)
    "AND event_ticker IN ("
    "  SELECT event_ticker FROM alpha_event_ledger "
    "  WHERE model_id = %s AND model_version = %s AND domain = %s "
    "  AND settled_at IS NOT NULL AND COALESCE(is_backtest, FALSE) = FALSE "
    # migration 052: exclude quarantined rows from the recency ranking too, or a
    # contaminated row's settled_at could claim a top-N slot the outer query then drops.
    "  AND NOT COALESCE(quarantined, FALSE) "
    "  AND event_ticker IS NOT NULL "
    "  GROUP BY event_ticker ORDER BY max(settled_at) DESC LIMIT %s"
    ") "
    "ORDER BY settled_at NULLS LAST"
)

# RPS series row. Same idempotent-on-the-settlement-set longitudinal contract as
# ``_SERIES_INSERT`` (``window_anchor`` in the natural key, migration 041), but
# populates the migration-040 rps columns + the migration-049 market-relative
# sidecar (``market_rps`` = the market ladder's mean RPS over the market-eligible
# subset; ``rps_skill`` = the PAIRED mean of market_rps − model_rps over those
# same events, positive = model beats the market; both NULL when no eligible
# events) + carries the per-bracket Brier/ECE as a
# calibration DIAGNOSTIC in the existing brier/calibration_mae columns.
# ``metric_kind='rps'`` discriminates these rows from the binary brier rows;
# ``rank_ic`` stays NULL (degenerate for a partition). A genuinely-new partition
# resolution advances ``window_anchor`` → a new point; a replay/restart re-scoring
# the same events reproduces it → ``ON CONFLICT DO UPDATE`` refreshes in place (no
# duplicate). This matters MORE for crypto than NFL: the crypto branch's per-event
# dedup (``_scored_events``) is in-memory, so a restart's replay WOULD re-score —
# the DB-level upsert is what makes that restart safe.
_SCALAR_SERIES_INSERT = (
    "INSERT INTO model_performance_series ("
    "model_id, model_version, domain, horizon_bucket, window_days, regime_id, "
    "n_observations, rank_ic, brier, calibration_mae, metric_kind, "
    "rps, rps_ci_low, rps_ci_high, top1_hit_rate, top1_baseline, n_events, "
    "market_rps, rps_skill, "
    "low_sample, window_anchor, computed_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
    "%s, %s, %s) "
    "ON CONFLICT ON CONSTRAINT model_performance_series_natural_key DO UPDATE SET "
    "n_observations = EXCLUDED.n_observations, "
    "rank_ic = EXCLUDED.rank_ic, "
    "brier = EXCLUDED.brier, "
    "calibration_mae = EXCLUDED.calibration_mae, "
    "rps = EXCLUDED.rps, "
    "rps_ci_low = EXCLUDED.rps_ci_low, "
    "rps_ci_high = EXCLUDED.rps_ci_high, "
    "top1_hit_rate = EXCLUDED.top1_hit_rate, "
    "top1_baseline = EXCLUDED.top1_baseline, "
    "n_events = EXCLUDED.n_events, "
    "market_rps = EXCLUDED.market_rps, "
    "rps_skill = EXCLUDED.rps_skill, "
    "low_sample = EXCLUDED.low_sample, "
    "computed_at = EXCLUDED.computed_at"
)

# Weather-CRPS cohort read (ADR-021 #52-weather). Mirrors ``_SCALAR_LEDGER_SELECT``
# (event-count-bounded; pulls EVERY leg — open + settled — of the N most-recently-
# RESOLVING weather events so the completeness gate waits for the WHOLE ladder), but
# also pulls ``realized_value`` (the true observed NWS scalar, DECISION 1). A weather
# event's ``event_ticker`` is the per-(city, date, metric-family) key — stamped by
# ``live_trader._record_alpha_prediction`` via ``scalar_bracket_event_id``
# (``WX:METRIC:DATE:CITY``), so the families never blend in the inner window and the
# scorer's per-metric filter keeps them apart.
# ``compute_weather_crps_scoreboard`` parses the threshold/direction/metric from the
# ``contract_id`` (and the aliased ``scalar_bracket_event_id``).
_CRPS_LEDGER_SELECT = (
    "SELECT predicted_prob, outcome, contract_id, predicted_at, settled_at, "
    "horizon_bucket, realized_value, approval_count, "
    "event_ticker AS scalar_bracket_event_id "
    "FROM alpha_event_ledger "
    "WHERE model_id = %s AND model_version = %s AND domain = %s "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND NOT COALESCE(quarantined, FALSE) "  # migration 052 (see _LEDGER_SELECT)
    # PR #2014: the ``weather_baseline`` observation rows (``record_only``, same
    # identity) are a SEPARATE cohort — never unioned into the decision-row series.
    # This read is weather-only by routing (``crps_domains``); crypto's
    # ``_SCALAR_LEDGER_SELECT`` deliberately carries no such predicate.
    "AND COALESCE(record_only, FALSE) = FALSE "
    "AND event_ticker IN ("
    "  SELECT event_ticker FROM alpha_event_ledger "
    "  WHERE model_id = %s AND model_version = %s AND domain = %s "
    "  AND settled_at IS NOT NULL AND COALESCE(is_backtest, FALSE) = FALSE "
    # migration 052: exclude quarantined rows from the recency ranking too, or a
    # contaminated row's settled_at could claim a top-N slot the outer query then drops.
    # Same argument for the observation rows (an observation-only event's settled_at).
    "  AND NOT COALESCE(quarantined, FALSE) "
    "  AND COALESCE(record_only, FALSE) = FALSE "
    "  AND event_ticker IS NOT NULL "
    "  GROUP BY event_ticker ORDER BY max(settled_at) DESC LIMIT %s"
    ") "
    "ORDER BY settled_at NULLS LAST"
)

# Weather-CRPS series row. Same idempotent-on-the-settlement-set longitudinal contract
# as ``_SERIES_INSERT`` (``window_anchor`` in the natural key, migration 041), now with
# ``metric`` ALSO in the natural key (migration 046) so the per-metric families
# (daily_high degrees, snowfall inches) never collide. Populates the migration-046
# ``crps``/``crps_ci_*`` columns; carries the per-leg Brier/ECE as a calibration
# DIAGNOSTIC in the existing brier/calibration_mae columns (never the headline — it is
# denser-ladder biased); ``rank_ic`` stays NULL (a CDF forecast has no single IC);
# ``metric_kind='crps'``. Like the scalar branch, the per-event dedup is in-memory so
# the DB-level upsert is what makes a restart-replay safe.
_CRPS_SERIES_INSERT = (
    "INSERT INTO model_performance_series ("
    "model_id, model_version, domain, horizon_bucket, window_days, regime_id, metric, "
    "n_observations, rank_ic, brier, calibration_mae, metric_kind, "
    "crps, crps_ci_low, crps_ci_high, n_events, "
    "low_sample, window_anchor, computed_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT ON CONSTRAINT model_performance_series_natural_key DO UPDATE SET "
    "n_observations = EXCLUDED.n_observations, "
    "rank_ic = EXCLUDED.rank_ic, "
    "brier = EXCLUDED.brier, "
    "calibration_mae = EXCLUDED.calibration_mae, "
    "crps = EXCLUDED.crps, "
    "crps_ci_low = EXCLUDED.crps_ci_low, "
    "crps_ci_high = EXCLUDED.crps_ci_high, "
    "n_events = EXCLUDED.n_events, "
    "low_sample = EXCLUDED.low_sample, "
    "computed_at = EXCLUDED.computed_at"
)

# Equities cross-sectional rank-IC row (ADR-021 Phase-2 PR-A). ONE row per
# (model, version, weekly rebalance): ``metric_kind=EQUITIES_COMPOSITE_METRIC_KIND``
# ('composite_rank_ic'), ``rank_ic`` = the COMPOSITE's cross-sectional IC vs
# T+horizon realized excess returns (the 7-source blend with this model_id in the
# equity slot — NOT this model_id's standalone IC), and
# ``n_observations`` = the number of names in the scored universe (Option A —
# n=rebalances over the series, n=names within a row; NO per-name ledger rows).
#
# Same idempotent-on-the-rebalance longitudinal contract as ``_SERIES_INSERT``
# (``window_anchor`` in the migration-041 natural key) — but here ``window_anchor``
# is the REBALANCE DATE, not max(settled_at): two models scored at the same
# rebalance share the anchor (different model_id), which is exactly what makes the
# Phase-2 gate's paired challenger↔incumbent join work. A re-persist of the same
# rebalance upserts in place (no duplicate point).
#
# ``universe_hash`` (migration 042) pins the scored name set so the gate can refuse
# a non-comparable (e.g. survivorship-biased) universe. ``rank_ic_ci_low/high`` are
# left NULL on the per-rebalance row ON PURPOSE: a name-resampled bootstrap CI of a
# SINGLE cross-section would be falsely tight (names within one rebalance are NOT
# independent — they share the market/sector factor). The honest CI is the
# aggregate over REBALANCES, which is the Phase-2 gate's job (PR-C), not this row's.
#
# The equities ``metric_kind`` is the self-documenting 'composite_rank_ic'
# (EQUITIES_COMPOSITE_METRIC_KIND), distinct from the generic 'rank_ic' the NFL
# binary scoreboard uses for its rank_ic COLUMN. DOMAIN is still a discriminator and
# the gate is per-domain. CROSS-DOMAIN METRIC ARITHMETIC IS FORBIDDEN — an equities
# composite IC and an NFL IC are not the same quantity and must never be averaged.
_EQUITIES_SERIES_INSERT = (
    "INSERT INTO model_performance_series ("
    "model_id, model_version, domain, horizon_bucket, window_days, regime_id, "
    "n_observations, rank_ic, rank_ic_ci_low, rank_ic_ci_high, hit_rate, "
    "metric_kind, universe_hash, low_sample, window_anchor, computed_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT ON CONSTRAINT model_performance_series_natural_key DO UPDATE SET "
    "n_observations = EXCLUDED.n_observations, "
    "rank_ic = EXCLUDED.rank_ic, "
    "rank_ic_ci_low = EXCLUDED.rank_ic_ci_low, "
    "rank_ic_ci_high = EXCLUDED.rank_ic_ci_high, "
    "hit_rate = EXCLUDED.hit_rate, "
    "universe_hash = EXCLUDED.universe_hash, "
    "low_sample = EXCLUDED.low_sample, "
    "computed_at = EXCLUDED.computed_at"
)


def persist_equities_rank_ic_point(
    db: _DbLike,
    *,
    model_id: str,
    model_version: int,
    rank_ic: float | None,
    n_observations: int,
    window_anchor: datetime,
    horizon_bucket: str,
    window_days: int,
    universe_hash: str | None,
    hit_rate: float | None = None,
    min_n_for_ci: int = DEFAULT_MIN_N_FOR_CI,
    max_ci_halfwidth: float | None = None,
    computed_at: datetime | None = None,
) -> None:
    """Write ONE equities cross-sectional rank-IC point to model_performance_series.

    The unified-series complement of the festina dashboard's
    ``festina_composite_stats`` write — callers DUAL-WRITE both (the dashboard
    keeps reading composite stats; the gate reads this series). Idempotent on the
    rebalance: a re-persist of the same ``(model_id, model_version, 'equities',
    horizon_bucket, window_days, regime_id=NULL, window_anchor)`` upserts in place.

    ``window_anchor`` MUST be the REBALANCE DATE (the period the IC reflects), not
    the compute wall-clock — that is what lets the Phase-2 gate join a challenger
    and the incumbent at the same rebalance. Per-row ``rank_ic_ci_*`` are written
    NULL on purpose (see ``_EQUITIES_SERIES_INSERT``: a single-cross-section
    name-bootstrap CI would be falsely tight; the across-rebalance CI is the gate's
    job). Every value is coerced via ``_py`` so a numpy scalar never reaches the
    psycopg2 driver.

    Small-sample guard (ADR-021 Phase-2 PR-B): ``low_sample`` is set when the scored
    universe has fewer than ``min_n_for_ci`` NAMES — a rebalance whose
    cross-section is too thin to trust. The per-rebalance CI is already NULL, so the
    guard's width ceiling is a no-op here; the count floor is what lets the Phase-2
    gate DROP a thin rebalance from the paired set rather than averaging its noisy
    IC in.
    """
    # PG-ONLY BY DESIGN — DO NOT add an equities `data/equities/rolling_ic.jsonl`
    # sidecar. Equities `composite_rank_ic` is served straight from
    # `model_performance_series` (the `/api/portal/rolling-ic` reader prefers the
    # DB path for equities). The JSONL sidecar (`ScoreboardSubscriber._append_sidecar`)
    # is deliberately wired ONLY for the settlement-bus domains (nfl/mlb/nhl/crypto/
    # weather); equities is excluded, and the ADR-002 90d-arbiter reads the DB series.
    # Regression-locked by tests/unit/monitoring/test_rolling_ic_endpoint.py
    # ::test_equities_sidecar_ignored_db_path_wins — an equities sidecar must never
    # shadow the canonical DB series, so adding one would break that test.
    computed_at = computed_at or datetime.now(UTC)
    # n = names in the universe; the marginal CI is NULL by design, so only the
    # count floor bites (the width ceiling has no width to measure).
    _ci_lo, _ci_hi, low_sample = guard_small_sample(
        n_observations,
        None,
        None,
        SmallSampleConfig(min_n_for_ci=min_n_for_ci, max_ci_halfwidth=max_ci_halfwidth),
    )
    db.execute(
        _EQUITIES_SERIES_INSERT,
        tuple(
            _py(v)
            for v in (
                model_id,
                model_version,
                "equities",
                horizon_bucket,
                window_days,
                None,  # regime_id — aggregate across regimes (per-regime: future)
                n_observations,  # = n names in the scored universe (Option A)
                rank_ic,
                None,  # rank_ic_ci_low — NULL per-rebalance (see module/SQL comment)
                None,  # rank_ic_ci_high — NULL per-rebalance (across-rebalance CI is PR-C)
                hit_rate,
                # COMPOSITE rank-IC (7-source blend), NOT model_id's standalone IC —
                # see EQUITIES_COMPOSITE_METRIC_KIND. Persist/paired-read/prereg share it.
                EQUITIES_COMPOSITE_METRIC_KIND,
                universe_hash,
                low_sample,  # thin-universe flag (PR-B); gate drops these from the pair
                window_anchor,
                computed_at,
            )
        ),
    )


# ── Strategy-PnL series (futures/commodity PSR + options expectancy, ADR-015/021) ──

# metric_kind values a strategy row may carry. 'psr' = Probabilistic Sharpe over a
# daily-return series (futures/commodity TSMOM sleeves); 'expectancy' = per-trade
# realized expectancy for event-driven option strategies (CSP — daily Sharpe LIES on
# lumpy negative-skew premium P&L, see execution/csp_executor/expectancy.py);
# 'cvar_reduction' = a hedger's tail-risk reduction vs its analytical baseline
# (score_round_for_hedger). Disjoint by construction from the forecast kinds
# (brier/rps/crps/composite_rank_ic) — CROSS-FAMILY METRIC ARITHMETIC IS FORBIDDEN.
STRATEGY_METRIC_KINDS = ("psr", "expectancy", "cvar_reduction")
STRATEGY_DOMAINS = ("futures", "commodity", "options")

# The row shape has no execution-provenance column, so a simulated stream (paper
# futures fills; the CSP NoopBroker sim) is discriminated IN the model_id itself:
# ``persist_strategy_series_point(sim=True)`` suffixes ':sim'. The measurement is an
# honest measurement OF A SIM — marked, never hidden, and never joinable with a live
# stream of the same strategy name (different model_id ⇒ different series).
STRATEGY_SIM_SUFFIX = ":sim"

# Strategy series row (migration-048 columns). Same idempotent-on-the-window-anchor
# longitudinal contract as ``_SERIES_INSERT`` (migration 041): ``window_anchor`` =
# the LAST return/settle date the point reflects, so a genuinely-new
# return/settlement advances it (a new point) while a replay/re-run over the same
# series reproduces it (an in-place upsert). ``metric`` (migration 046) carries the
# metric_kind so two strategy metric families for the same (model, window, anchor)
# never collide in the natural key. Forecast columns (rank_ic/brier/…) stay NULL —
# a PSR is not an IC and must never be read as one.
_STRATEGY_SERIES_INSERT = (
    "INSERT INTO model_performance_series ("
    "model_id, model_version, domain, horizon_bucket, window_days, regime_id, metric, "
    "n_observations, metric_kind, psr, psr_ci_low, psr_ci_high, dsr, "
    "expectancy_cents, profit_factor, cvar5_cents, cvar_reduction, "
    "low_sample, window_anchor, computed_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT ON CONSTRAINT model_performance_series_natural_key DO UPDATE SET "
    "n_observations = EXCLUDED.n_observations, "
    "psr = EXCLUDED.psr, "
    "psr_ci_low = EXCLUDED.psr_ci_low, "
    "psr_ci_high = EXCLUDED.psr_ci_high, "
    "dsr = EXCLUDED.dsr, "
    "expectancy_cents = EXCLUDED.expectancy_cents, "
    "profit_factor = EXCLUDED.profit_factor, "
    "cvar5_cents = EXCLUDED.cvar5_cents, "
    "cvar_reduction = EXCLUDED.cvar_reduction, "
    "low_sample = EXCLUDED.low_sample, "
    "computed_at = EXCLUDED.computed_at"
)

# The headline column each strategy metric_kind must supply — a point whose own
# headline is NULL is a fake-zero series point and is refused (ADR-021).
_STRATEGY_HEADLINE_FIELD = {
    "psr": "psr",
    "expectancy": "expectancy_cents",
    "cvar_reduction": "cvar_reduction",
}


def persist_strategy_series_point(
    db: _DbLike,
    *,
    model_id: str,
    model_version: int,
    domain: str,
    metric_kind: str,
    n_observations: int,
    min_observations: int,
    window_anchor: datetime,
    window_days: int,
    sim: bool,
    psr: float | None = None,
    psr_ci_low: float | None = None,
    psr_ci_high: float | None = None,
    dsr: float | None = None,
    expectancy_cents: float | None = None,
    profit_factor: float | None = None,
    cvar5_cents: float | None = None,
    cvar_reduction: float | None = None,
    low_sample: bool = False,
    horizon_bucket: str = "all",
    computed_at: datetime | None = None,
    data_root: Path | None = None,
) -> dict[str, Any] | None:
    """Write ONE per-(strategy, params_version) quality point (migration 048).

    The strategy-flywheel complement of :func:`persist_equities_rank_ic_point`:
    ``model_id`` = the strategy/config name (``config_id`` for a CSP config),
    ``model_version`` = the integer params_version. ``window_anchor`` MUST be the
    LAST return/settle date the point reflects (NOT the compute wall-clock) so a
    re-run over the same series upserts in place while genuine new data advances
    the longitudinal series.

    HONESTY GATES (ADR-021 — fail closed, return None + DEBUG log; a refused
    point is a MISSING point, never a fabricated one):

    * empty series (``n_observations <= 0``) — nothing was measured;
    * ``n_observations < min_observations`` — below the caller's canonical floor
      (reuse the ``futures_psr_passes`` / ``MIN_TRADES_FOR_FITNESS`` thresholds,
      do not invent new ones);
    * the metric_kind's own headline value is None — a NULL-headline row is a
      fake-zero series point.

    ``sim=True`` suffixes ``model_id`` with :data:`STRATEGY_SIM_SUFFIX` (the row
    shape has no provenance column — the identity IS the discriminator). When
    ``data_root`` is given, the headline is also mirrored to
    ``data/<domain>/rolling_ic.jsonl`` in the scalar-sidecar shape (``rank_ic``
    explicitly None — a PSR/expectancy is NOT an IC; the metric travels under its
    own key). Returns the sidecar-shaped record on success.
    """
    if metric_kind not in STRATEGY_METRIC_KINDS:
        raise ValueError(f"metric_kind {metric_kind!r} not in {STRATEGY_METRIC_KINDS}")
    if domain not in STRATEGY_DOMAINS:
        raise ValueError(f"domain {domain!r} not in {STRATEGY_DOMAINS}")
    if n_observations <= 0:
        logger.debug(
            "persist_strategy_series_point: empty series for %s v%s (%s/%s) — refused",
            model_id,
            model_version,
            domain,
            metric_kind,
        )
        return None
    if n_observations < min_observations:
        logger.debug(
            "persist_strategy_series_point: n=%d < floor %d for %s v%s (%s/%s) — refused",
            n_observations,
            min_observations,
            model_id,
            model_version,
            domain,
            metric_kind,
        )
        return None
    values = {
        "psr": psr,
        "psr_ci_low": psr_ci_low,
        "psr_ci_high": psr_ci_high,
        "dsr": dsr,
        "expectancy_cents": expectancy_cents,
        "profit_factor": profit_factor,
        "cvar5_cents": cvar5_cents,
        "cvar_reduction": cvar_reduction,
    }
    headline = _STRATEGY_HEADLINE_FIELD[metric_kind]
    if values[headline] is None:
        logger.debug(
            "persist_strategy_series_point: %s is None for %s v%s (%s/%s) — refused",
            headline,
            model_id,
            model_version,
            domain,
            metric_kind,
        )
        return None

    if sim and not model_id.endswith(STRATEGY_SIM_SUFFIX):
        model_id = model_id + STRATEGY_SIM_SUFFIX
    computed_at = computed_at or datetime.now(UTC)
    db.execute(
        _STRATEGY_SERIES_INSERT,
        tuple(
            _py(v)
            for v in (
                model_id,
                model_version,
                domain,
                horizon_bucket,
                window_days,
                None,  # regime_id — aggregate across regimes (per-regime: future)
                metric_kind,  # metric natural-key discriminator (migration 046)
                n_observations,
                metric_kind,
                values["psr"],
                values["psr_ci_low"],
                values["psr_ci_high"],
                values["dsr"],
                values["expectancy_cents"],
                values["profit_factor"],
                values["cvar5_cents"],
                values["cvar_reduction"],
                low_sample,
                window_anchor,
                computed_at,
            )
        ),
    )

    record: dict[str, Any] = {
        "computed_at": computed_at.isoformat(),
        "metric_kind": metric_kind,
        # The metric under its OWN name; rank_ic explicitly None (never mislabel a
        # PSR/expectancy as an IC — the scalar-RPS sidecar precedent).
        "rank_ic": None,
        headline: _py(values[headline]),
        "n_observations": n_observations,
        "low_sample": low_sample,
        "sim": sim,
        "model_id": model_id,
        "model_version": model_version,
    }
    for k, v in values.items():
        if v is not None and k != headline:
            fv = _py(v)
            # An infinite profit_factor (no losing trades yet) is kept in the PG row
            # but dropped from the JSONL mirror — 'Infinity' is not strict JSON.
            if isinstance(fv, float) and not math.isfinite(fv):
                continue
            record[k] = fv
    if data_root is not None:
        path = Path(data_root) / domain / "rolling_ic.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    return record


class _BoundedSet:
    """A membership set with FIFO eviction above ``max_size`` (insertion-ordered).

    The subscriber's replay dedup (``_seen``) and per-event recompute dedup
    (``_scored_events``) are OPTIMIZATIONS — the ``model_performance_series``
    natural-key upsert (``window_anchor``/``metric`` in the key, migrations 041/046)
    is the real idempotency backstop. So evicting an old key at worst causes ONE
    redundant recompute that simply upserts in place; it can never double-count a
    series point. Bounding them keeps a long-running subscriber's memory flat instead
    of growing one entry per settled event forever (panel review 2026-06-29).

    Preserves the ``in`` / ``add`` / ``update`` surface the sets were used through.
    """

    __slots__ = ("_d", "_max")

    def __init__(self, max_size: int = 100_000) -> None:
        self._d: OrderedDict[str, None] = OrderedDict()
        self._max = max_size

    def __contains__(self, key: str) -> bool:
        return key in self._d

    def __len__(self) -> int:
        return len(self._d)

    def add(self, key: str) -> None:
        self._d[key] = None
        self._d.move_to_end(key)
        while len(self._d) > self._max:
            self._d.popitem(last=False)  # evict oldest

    def update(self, keys: Iterable[str]) -> None:
        for key in keys:
            self.add(key)


class ScoreboardSubscriber:
    """Settlement-bus subscriber that computes + persists the quality series.

    Best-effort by construction: a ``None`` / unavailable DB or any failure
    degrades to a logged no-op. ``db`` defaults to the shared pool; tests inject
    a fake implementing :class:`_DbLike`.

    OFF THE SETTLE PATH (``defer=True``, which ``cli/factory.py`` sets). This
    docstring previously said failures "never block the settle path", which was
    true of the FAILURE path and false of the success one: the bus dispatches its
    9 subscribers synchronously, and scoring did PG I/O plus computation inline
    while every other subscriber and the settle itself waited. Deferred, the bus
    thread only enqueues; a single worker does the work.

    Ordering is preserved and strengthened. ``AlphaEventLedger`` is subscribed
    BEFORE this class (``cli/factory.py``) and commits ``mark_settled`` during
    its own synchronous turn, so a worker running strictly later always observes
    the settlement it was handed — the visibility the partition pre-filter's
    COUNT depends on.

    A full queue DROPS and counts (``dropped_queue_full``) rather than applying
    backpressure, because blocking the producer would reinstate the coupling this
    removes. Drops are logged at ``error``: a lost measurement is this class's
    one unacceptable failure, so it must never be silent.
    """

    def __init__(
        self,
        db: _DbLike | None = None,
        *,
        config: ScoreboardConfig | None = None,
        ledger: Any | None = None,
        defer: bool = False,
        queue_maxsize: int = 10_000,
    ) -> None:
        """``defer=True`` runs scoring on a worker thread instead of the caller's.

        Defaults to False so every existing test keeps its synchronous
        assert-right-after-publish shape; ``cli/factory.py`` opts production in.
        That split is deliberate — determinism is what a test needs and latency
        isolation is what the settle path needs, and they are not the same thing.
        """
        self._db_explicit = db
        self._config = config or ScoreboardConfig()
        # Optional handle to the settlement-side AlphaEventLedger so the scoreboard
        # can surface ITS health counters (skipped_missing_identity /
        # unmatched_settlements) in the output — a biased denominator must be
        # visible (panel order). None when not wired (counters just omitted).
        self._ledger = ledger
        # Replay dedup (contract|settled_at|prediction_id). Bounded (FIFO eviction) so a
        # long-running subscriber's memory stays flat; the series natural-key upsert is
        # the real idempotency backstop, so an evicted key only risks a harmless
        # redundant recompute, never a double-counted point.
        self._seen = _BoundedSet()
        # Per-event recompute dedup: an event id lands here once it has been scored
        # COMPLETE, so a later co-settling leg (or a replay) of the SAME event is a
        # no-op (panel: batch-by-event, not N redundant recomputes). A still-incomplete
        # event is NOT added, so its eventual completion still triggers exactly one
        # scoring recompute. Bounded for the same reason as ``_seen``.
        self._scored_events = _BoundedSet()
        # ADR-027 D6 / #53: run OFF the settlement bus. `on_settlement` used to do
        # PG I/O and scoreboard computation INLINE while the settle path blocked,
        # despite this module's docstring claiming otherwise. `defer=True` makes
        # the claim true: the bus thread only enqueues.
        #
        # Exactly ONE worker thread, deliberately. Every piece of subscriber state
        # (`_scored_events`, `_seen`, the counters) was written assuming a single
        # caller; a pool would need all of it made thread-safe for no gain, since
        # the work is IO-bound on one PG connection anyway.
        self._defer = defer
        self._queue: queue.Queue[SettlementEvent] | None = None
        self._worker: threading.Thread | None = None
        self._stopping = threading.Event()
        if defer:
            self._queue = queue.Queue(maxsize=queue_maxsize)
            self._worker = threading.Thread(
                target=self._drain_forever, name="scoreboard-worker", daemon=True
            )
            self._worker.start()
            # Drain on normal interpreter exit. The bus has no subscriber-shutdown
            # seam to hook, and a daemon thread would otherwise be killed with
            # work still queued — silently losing measurements.
            #
            # HONEST BOUND: this covers a clean exit and SIGTERM-handled shutdown.
            # It does NOT cover SIGKILL or a hard crash, where up to `queue_maxsize`
            # events are lost. That is acceptable because `model_performance_series`
            # upserts on a natural key and `settlement_reconciler` back-fills aged
            # rows — but it IS a real bound, not a solved problem.
            atexit.register(self.close)

        # Health counters (panel: a biased denominator must be visible).
        self.skipped_no_identity = 0  # settlements with no model_id/version to attribute
        # Events dropped because the worker fell behind. NEVER silent — a dropped
        # settlement is a lost measurement, which is this subscriber's whole point.
        self.dropped_queue_full = 0
        # Legs skipped by the cheap partition pre-filter (2026-07-31 memory incident).
        self.skipped_incomplete_partition = 0
        self.skipped_backtest = 0
        self.skipped_non_series = 0  # settles outside the domain's series prefixes
        self.computed = 0
        self.last_result: ScoreboardResult | None = None
        self.last_scalar_result: ScalarBracketResult | None = None

    @property
    def _db(self) -> _DbLike | None:
        if self._db_explicit is not None:
            return self._db_explicit
        try:
            from sibyl.db import get_db

            return get_db()
        except Exception:
            logger.debug("ScoreboardSubscriber: no DB available", exc_info=True)
            return None

    @staticmethod
    def _settlement_key(event: SettlementEvent) -> str:
        """Same dedup identity as the ledger (prediction + contract + settle time)."""
        settled = getattr(event, "settled_at", None)
        settled_s = settled.isoformat() if isinstance(settled, datetime) else ""
        pid = getattr(event, "prediction_id", None) or ""
        return f"{pid}|{getattr(event, 'contract_id', '')}|{settled_s}"

    def on_settlement(self, event: SettlementEvent) -> None:
        """Hand the event to the worker (defer=True) or score it inline.

        In deferred mode this returns after an enqueue — no PG I/O, no compute,
        nothing that can block the settle path for the other 8 subscribers.
        """
        if self._defer and self._queue is not None:
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                # Do NOT block the settle path to apply backpressure — that is the
                # exact coupling this change removes. Drop, and say so loudly:
                # silence here would be a lost measurement rendered as success.
                self.dropped_queue_full += 1
                logger.error(
                    "scoreboard queue FULL (%d dropped total) — dropping settlement %s; "
                    "measurements are being lost, the worker cannot keep up",
                    self.dropped_queue_full,
                    getattr(event, "contract_id", "?"),
                )
                self._alert_dropped(getattr(event, "contract_id", "?"))
            return
        self._score_now(event)

    def _alert_dropped(self, contract_id: str) -> None:
        """Escalate a drop to the incident pipeline, not just the log.

        Panel review: moving failure off the settle path is the point of this
        change, but moving LOSS into a counter nobody reads would convert a
        latency problem into a silent correctness one — the exact shape of the
        2026-07-31 incident where a correct detector wrote to a journal for five
        days unread. A dropped settlement is a permanently lost measurement.

        Rate-limited to the 1st, 10th, 100th... drop so a sustained stall reports
        without becoming the flood it is warning about.
        """
        n = self.dropped_queue_full
        if n not in _DROP_ALERT_AT and n % 1000 != 0:
            return
        try:
            from sibyl.monitoring.webhooks import EVENT_SYSTEM, WebhookNotifier

            WebhookNotifier.from_env().notify_sync(
                EVENT_SYSTEM,
                f"scoreboard dropping settlements ({n} lost) — measurement series has holes",
                details={
                    "dropped_total": n,
                    "queue_depth": self.queue_depth,
                    "last_dropped_contract": contract_id,
                    "worker_alive": self.worker_alive,
                },
                severity="critical",
            )
        except Exception:  # noqa: BLE001 - alerting must never break the settle path
            logger.warning("scoreboard drop alert failed", exc_info=True)

    @property
    def queue_depth(self) -> int:
        """Pending events. 0 when not deferring."""
        return self._queue.qsize() if self._queue is not None else 0

    @property
    def worker_alive(self) -> bool:
        """False means the scoreboard has silently stopped scoring."""
        return bool(self._worker is not None and self._worker.is_alive())

    def worker_health(self) -> dict[str, Any]:
        """Snapshot for the persisted health payload — a counter needs a consumer."""
        return {
            "scoreboard_defer": self._defer,
            "scoreboard_queue_depth": self.queue_depth,
            "scoreboard_dropped_queue_full": self.dropped_queue_full,
            "scoreboard_worker_alive": self.worker_alive if self._defer else None,
            "scoreboard_skipped_non_series": self.skipped_non_series,
        }

    def _drain_forever(self) -> None:
        """Worker loop. Never raises — a dead worker is a silent scoreboard."""
        while not self._stopping.is_set():
            try:
                event = self._queue.get(timeout=0.5)  # type: ignore[union-attr]
            except queue.Empty:
                continue
            try:
                self._score_now(event)
            except Exception:  # noqa: BLE001 - the loop must outlive any one event
                logger.warning("scoreboard worker failed on an event", exc_info=True)
            finally:
                self._queue.task_done()  # type: ignore[union-attr]

    def drain(self, timeout: float = 30.0) -> bool:
        """Block until the queue is empty. For shutdown and for deterministic tests.

        Returns False on timeout rather than raising — callers are shutdown paths.
        """
        if not self._defer or self._queue is None:
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        logger.warning("scoreboard drain timed out with %d queued", self._queue.qsize())
        return False

    def close(self, timeout: float = 30.0) -> None:
        """Drain, then stop the worker. Safe to call twice."""
        self.drain(timeout)
        self._stopping.set()
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=5.0)

    def _score_now(self, event: SettlementEvent) -> None:
        """Compute + persist a series point for the settling model. Fail-soft."""
        try:
            self._on_settlement(event)
        except Exception:
            # Panel order: a scoreboard write failure must NEVER break the settle
            # path. Loud-but-swallowed.
            logger.warning(
                "ScoreboardSubscriber failed on %s",
                getattr(event, "contract_id", "?"),
                exc_info=True,
            )

    def _on_settlement(self, event: SettlementEvent) -> None:
        domain = getattr(event, "domain", "") or ""
        is_scalar = domain in self._config.scalar_bracket_domains
        is_crps = domain in self._config.crps_domains
        if not is_scalar and not is_crps and domain not in self._config.domains:
            return  # binary (NFL/MLB); scalar-bracket (crypto) + CRPS (weather) routed below.

        # Backtest pollution gate. walk_forward_live publishes to its OWN
        # SettlementBus (not this factory hub), so production never sees backtest
        # events — but honour an explicit marker if a future event carries one.
        if bool(getattr(event, "is_backtest", False)):
            self.skipped_backtest += 1
            return

        # Replay dedup (the 11x economics gotcha).
        key = self._settlement_key(event)
        if key in self._seen:
            logger.debug("ScoreboardSubscriber: duplicate settlement %s ignored", key)
            return
        self._seen.add(key)

        model_id = getattr(event, "model_id", None)
        model_version = getattr(event, "model_version", None)
        if not model_id or model_version is None:
            # Can't attribute the series to a model — count it (visible), skip.
            self.skipped_no_identity += 1
            logger.warning(
                "ScoreboardSubscriber: settlement %s has no model identity "
                "(model_id=%r model_version=%r); no series point. skipped=%d",
                getattr(event, "contract_id", "?"),
                model_id,
                model_version,
                self.skipped_no_identity,
            )
            return

        db = self._db
        if db is None:
            return

        if is_crps:
            self._on_settlement_crps(event, db, domain, str(model_id), int(model_version))
            return

        if is_scalar:
            self._on_settlement_scalar(event, db, domain, str(model_id), int(model_version))
            return

        # Panel F3 (2026-08-06): a settlement for a contract the domain's series
        # will prefix-EXCLUDE (Fed partition legs, sports season futures) leaves
        # the scoreable cohort unchanged — recomputing would only append a
        # redundant identical sidecar point per excluded-leg settle.
        _prefixes = _BINARY_GAME_TICKER_PREFIXES.get(domain)
        _cid = str(getattr(event, "contract_id", "") or "")
        if _prefixes and not _cid.startswith(_prefixes):
            # Counted, never silent (panel backfill): a stale allowlist dropping
            # a future legitimate series must be visible in worker health.
            self.skipped_non_series += 1
            logger.debug(
                "ScoreboardSubscriber: %s settlement %s outside the series prefixes — no recompute",
                domain,
                _cid,
            )
            return

        # Binary (NFL/MLB) recompute — shared with the on-demand rescore so the two
        # paths can never diverge (the #1133 dedup must apply identically to both).
        self._recompute_binary(db, domain, str(model_id), int(model_version))

    def _ledger_health(self, model_id: str, model_version: int) -> dict[str, Any]:
        """The settlement-side ledger's own health counters, when it is wired.

        Correction to this PR's first draft: ``unmatched_settlements`` and
        ``skipped_missing_identity`` were ALREADY stamped by all three paths
        before this change (PR #1715, six sites). The stale note beside the call
        site said "(when wired)" and I read it as a statement of fact — a comment
        that justified a claim, believed instead of checked. Only
        ``unmatched_approvals`` is newly surfaced here.

        That one is what a gate reading ``acted_contracts`` needs: crypto's ladder
        writes at END of cycle while approvals fire DURING it, so a contract's
        first tracked cycle has no row to count against. Those losses concentrate
        on new listings, so an acted cohort with a non-zero unmatched count is
        CENSORED, not merely smaller.

        Reported PER MODEL. One ``AlphaEventLedger`` serves every domain, so the
        bare process-lifetime total would stamp crypto's dropped approvals onto
        weather's series point — an error bar that describes a different book than
        the row it annotates. The two legacy keys keep their existing
        process-global meaning rather than silently changing under readers; they
        are named without the ``_this_model`` suffix that marks the scoped one.
        """
        ledger = self._ledger
        if ledger is None:
            return {}
        out: dict[str, Any] = {}
        for name in ("unmatched_settlements", "skipped_missing_identity"):
            value = getattr(ledger, name, None)
            if value is not None:
                out[f"ledger_{name}"] = value
        by_model = getattr(ledger, "unmatched_approvals_by_model", None)
        if by_model is not None:
            out["ledger_unmatched_approvals_this_model"] = int(
                by_model.get((str(model_id), model_version), 0)
            )
        return out

    @staticmethod
    def _acted_counts(
        rows: list[dict[str, Any]], *, event_key: str | None = None
    ) -> dict[str, int]:
        """How many of the SCORED rows the book actually acted on.

        Derived from the cohort rows the series was just computed from — never a
        second query. That is not an optimisation, it is the correctness
        requirement: the scalar/CRPS paths window by ``scalar_window_events`` (an
        EVENT count) while a ``settled_at >= now() - window_days`` query windows by
        TIME, so an independent query would describe a different set of rows than
        the series it annotates, for crypto above all.

        Counted per contract, never summed: ``approval_count`` is a per-row counter
        and one contract can carry many rows (85 open at once was observed), so a
        SUM reports a multiple of the decisions actually taken. The only question
        this can answer is boolean — was this forecast acted on.

        ``event_key`` additionally reports the count in the scalar/CRPS series' OWN
        unit (events), since those headline an RPS/CRPS over ``n_events``:
        contracts and events are not a ratio.
        """
        acted_contracts: set[str] = set()
        acted_events: set[str] = set()
        for r in rows:
            flag = r.get("contract_acted")
            if flag is None:
                count = r.get("approval_count")
                flag = count is not None and int(count) > 0
            if not flag:
                continue
            cid = r.get("contract_id")
            if cid is not None:
                acted_contracts.add(str(cid))
            if event_key is not None and r.get(event_key) is not None:
                acted_events.add(str(r[event_key]))
        out = {"acted_contracts": len(acted_contracts)}
        if event_key is not None:
            out["acted_events"] = len(acted_events)
        return out

    def _recompute_binary(
        self, db: _DbLike, domain: str, model_id: str, model_version: int
    ) -> bool:
        """Recompute + upsert the BINARY (Brier/IC) series point for ONE key from the
        CURRENT (deduped) ledger window. Shared by ``_on_settlement`` (per settlement)
        and ``rescore_binary_series`` (on-demand backfill). Idempotent: ``window_anchor``
        (= MAX settled_at) is deterministic + dedup-invariant, so the ON CONFLICT upsert
        rewrites the same row in place. Returns True iff a point was persisted."""
        cutoff = datetime.now(UTC) - timedelta(days=self._config.window_days)
        rows = db.fetch_all_dicts(
            _LEDGER_SELECT,
            (model_id, model_version, domain, cutoff, _SERIES_EPOCH.get(domain, _EPOCH_FLOOR)),
        )
        # Game-ticker guard (2026-07-12): the binary game domains' series score
        # GAME contracts only. The off-season NFL sweep recorded 6,265
        # season-futures predictions (legacy ``KXNFL-{YY}-WIN-{TEAM}``, no
        # opponent/date) under the GAME model — when those settle (~Jan 2027)
        # they'd blend a different bet class into the model's game Brier/IC.
        # Excluded rows are COUNTED into health below, never silently dropped.
        prefix = _BINARY_GAME_TICKER_PREFIXES.get(domain)
        n_non_game = 0
        excluded_sample: list[str] = []
        if prefix:
            game_rows = [r for r in rows if str(r.get("contract_id") or "").startswith(prefix)]
            n_non_game = len(rows) - len(game_rows)
            if n_non_game:
                # Sample of WHAT was excluded, not just how many (panel round):
                # a count spike from a new legit ticker scheme must be
                # diagnosable from the health dict without a ledger query.
                excluded_sample = sorted(
                    {
                        str(r.get("contract_id") or "")
                        for r in rows
                        if not str(r.get("contract_id") or "").startswith(prefix)
                    }
                )[:5]
                logger.warning(
                    "scoreboard %s v%s domain=%s: excluded %d non-game ledger row(s) "
                    "(ticker not %s*) from the game series; sample=%s",
                    model_id,
                    model_version,
                    domain,
                    n_non_game,
                    prefix,
                    excluded_sample,
                )
            rows = game_rows
        # WS-3 epoch guard (see _SERIES_EPOCH): drop rows recorded before the
        # domain's series epoch — their predicted_prob is the pre-#1161 flipped
        # bet-confidence, and one launch over mixed history poisons the series
        # the promotion gates read. Python-side like the dedup backstop (the
        # unit FakeDbs don't execute SQL); counted into health, never silent.
        epoch = _SERIES_EPOCH.get(domain)
        n_pre_epoch = 0
        if epoch is not None:

            def _post_epoch(r: dict[str, Any]) -> bool:
                ts = r.get("predicted_at")
                if not isinstance(ts, datetime):
                    return False
                if ts.tzinfo is None:
                    # UTC-only system: PG timestamptz always returns aware, so a
                    # naive value can only come from a test fixture — assume UTC
                    # rather than dropping the row (panel DS3: assumption made
                    # visible, not silent).
                    ts = ts.replace(tzinfo=UTC)
                return ts >= epoch

            fresh_rows = [r for r in rows if _post_epoch(r)]
            n_pre_epoch = len(rows) - len(fresh_rows)
            if n_pre_epoch:
                logger.warning(
                    "scoreboard %s v%s domain=%s: excluded %d pre-epoch ledger row(s) "
                    "(predicted_at < %s) from the series",
                    model_id,
                    model_version,
                    domain,
                    n_pre_epoch,
                    epoch.isoformat(),
                )
            rows = fresh_rows
        # Collapse paper-daemon re-emissions to ONE settled row per contract (the
        # earliest/decision-time ``predicted_at``) BEFORE counting/scoring. Without
        # this, a held bet's many re-emitted settled rows each count as an
        # independent observation — inflating n, faking a tight CI, and freezing the
        # metric at zero prediction variance (see ``_dedupe_earliest_per_contract``).
        # The crypto scalar branch dedups inside ``compute_scalar_bracket_scoreboard``.
        #
        # As of task #55 the same dedup is also pushed down to SQL (the DISTINCT ON in
        # ``_LEDGER_SELECT``), so in prod only one row per contract is fetched. This
        # Python call is KEPT as the tested + idempotent backstop: re-deduping rows
        # already deduped in SQL is a no-op, and the in-memory unit FakeDbs do NOT
        # execute the SQL (they return every row and substring-match the query), so
        # the Python path is what the unit tests exercise. Running both is correct.
        rows = _dedupe_earliest_per_contract(rows)
        n_settled = len(rows)
        if n_settled < self._config.min_observations:
            logger.debug(
                "ScoreboardSubscriber: only %d settled rows for %s v%s (<%d) — no point",
                n_settled,
                model_id,
                model_version,
                self._config.min_observations,
            )
            return False

        result = compute_scoreboard(
            rows,
            model_id=model_id,
            model_version=model_version,
            domain=domain,
            config=self._config,
            metric_kind="brier",  # NFL is binary
        )
        # Surface the ledger-health counters alongside the cohort sizes so a
        # biased denominator is visible (panel order). The scoreboard's own
        # skipped/backtest counters plus the settlement-side ledger's
        # skipped_missing_identity / unmatched_settlements (when wired).
        result.health["window_days"] = self._config.window_days
        result.health.update(self.worker_health())
        result.health["scoreboard_skipped_no_identity"] = self.skipped_no_identity
        result.health["scoreboard_skipped_backtest"] = self.skipped_backtest
        result.health.update(self._ledger_health(model_id, model_version))
        # How many scored forecasts the book actually traded. A series whose
        # cohort was never acted on measures forecast skill, not a working book —
        # crypto ran 48 days in exactly that state and no series said so.
        result.health.update(self._acted_counts(rows))
        if prefix:
            result.health["non_game_rows_excluded"] = n_non_game
            if excluded_sample:
                result.health["non_game_excluded_sample"] = excluded_sample
        if epoch is not None:
            # In prod the SQL pushdown already filtered pre-epoch rows, so this
            # counts what the BACKSTOP caught (NULL-predicted_at rows, and
            # everything under FakeDbs); the SQL-side exclusion is attested by
            # series_epoch presence, not this counter (panel backfill).
            result.health["pre_epoch_rows_excluded"] = n_pre_epoch
            result.health["series_epoch"] = epoch.isoformat()
        # Ladder legs of one release share the realized scalar (dependent
        # observations, panel F4) — surface how many independent EVENT groups
        # back n_settled so a reader never mistakes 40 strikes of one GDP print
        # for 40 observations. Cluster bootstrap by release is the follow-up;
        # this is the honesty light.
        result.health["n_event_groups"] = len(
            {str(r["contract_id"]).rsplit("-", 1)[0] for r in rows if r.get("contract_id")}
        )
        if self._ledger is not None:
            result.health["ledger_skipped_missing_identity"] = getattr(
                self._ledger, "skipped_missing_identity", None
            )
            result.health["ledger_unmatched_settlements"] = getattr(
                self._ledger, "unmatched_settlements", None
            )

        self._persist_series(db, result)
        self._write_sidecar(result)
        self.computed += 1
        self.last_result = result
        logger.info(
            "scoreboard %s v%s domain=%s: signal n=%d brier=%s rank_ic=%s | "
            "executed n=%d gross_ret=%s net_ret=%s (gross=%s)",
            model_id,
            model_version,
            domain,
            result.signal.n,
            _fmt(result.signal.brier),
            _fmt(result.signal.rank_ic),
            result.executed.n,
            _fmt(result.executed.realized_return_gross),
            _fmt(result.executed.realized_return_net),
            result.health.get("realized_return_is_gross"),
        )
        return True

    def rescore_binary_series(self, db: _DbLike | None = None) -> dict[str, int]:
        """One-shot BACKFILL: recompute every binary ``(model, version, domain)`` series
        from the CURRENT (deduped) ledger, decoupled from new settlements.

        Heals a stale pre-#1133 point that froze at the wrong ``n``: a low-velocity
        series (e.g. a single settled mlb contract that the paper daemon re-emitted
        12×, scored before the #1133/#55 contract-id dedup existed) gets NO further
        settlement to re-trigger the now-deduping compute, so the inflated point
        survives — the #1133 commit's "corrects existing PG data" step was never wired
        to a backfill. This is that backfill. Idempotent (``window_anchor`` upsert),
        observe-only, fail-soft. nfl + mlb are both healed (crypto scalar self-heals via
        its high settlement velocity; weather-CRPS is recomputed on its daily settle).
        Returns ``{"keys": N, "rescored": M}``."""
        db = db if db is not None else self._db
        if db is None:
            return {"keys": 0, "rescored": 0}
        binary_domains = list(self._config.domains)
        if not binary_domains:
            return {"keys": 0, "rescored": 0}
        try:
            keys = db.fetch_all_dicts(_DISTINCT_BINARY_KEYS_SELECT, (binary_domains,))
        except Exception:
            logger.warning("rescore_binary_series: key lookup failed", exc_info=True)
            return {"keys": 0, "rescored": 0}
        n_keys = 0
        n_rescored = 0
        for k in keys:
            mid, mver, dom = k.get("model_id"), k.get("model_version"), k.get("domain")
            if not mid or mver is None or not dom:
                continue
            n_keys += 1
            try:
                if self._recompute_binary(db, str(dom), str(mid), int(mver)):
                    n_rescored += 1
            except Exception:
                logger.warning(
                    "rescore_binary_series: recompute failed for %s/%s/%s",
                    mid,
                    mver,
                    dom,
                    exc_info=True,
                )
        logger.info("rescore_binary_series: %d binary key(s), %d rescored", n_keys, n_rescored)
        return {"keys": n_keys, "rescored": n_rescored}

    def _persist_series(self, db: _DbLike, result: ScoreboardResult) -> None:
        s = result.signal
        e = result.executed
        # Small-sample guards (ADR-021 Phase-2 PR-B). Each CI is guarded by its OWN
        # cohort n — Brier over the full signal cohort (``s.n``), rank IC over the
        # side_known subset (``s.n_directional``) — so a thin directional cohort
        # nulls the IC CI without touching a healthy Brier CI. ``low_sample`` tracks
        # the AUTHORITATIVE metric named by ``metric_kind`` (Brier for a binary
        # domain) — the quantity the gate scores on.
        ss = self._config.small_sample
        brier_lo, brier_hi, low_brier = guard_small_sample(s.n, s.brier_ci_low, s.brier_ci_high, ss)
        ic_lo, ic_hi, _low_ic = guard_small_sample(
            s.n_directional, s.rank_ic_ci_low, s.rank_ic_ci_high, ss
        )
        low_sample = low_brier
        result.health["low_sample"] = low_sample
        # calibration_mae := ECE (the count-weighted mean absolute calibration
        # error). realized_return_after_costs := NET return, NULL when no costed
        # rows (never net-of-zero). Every value is run through ``_py`` so a stray
        # numpy scalar (which psycopg2 cannot adapt) never reaches the driver.
        db.execute(
            _SERIES_INSERT,
            tuple(
                _py(v)
                for v in (
                    result.model_id,
                    result.model_version,
                    result.domain,
                    result.horizon_bucket,
                    result.window_days,
                    None,  # regime_id — aggregate across regimes in PR-2
                    s.n,
                    s.rank_ic,
                    ic_lo,
                    ic_hi,
                    s.brier,
                    brier_lo,
                    brier_hi,
                    s.log_loss,
                    s.ece,
                    s.hit_rate,
                    s.edge_vs_market,
                    e.realized_return_net,
                    result.metric_kind,
                    low_sample,
                    result.window_anchor,
                    result.computed_at,
                )
            ),
        )

    def _write_sidecar(self, result: ScoreboardResult) -> None:
        """Append the portal-parseable headline to data/<domain>/rolling_ic.jsonl."""
        self._append_sidecar(result.domain, sidecar_record(result))

    def _append_sidecar(self, domain: str, record: dict[str, Any]) -> None:
        path = self._config.data_root / domain / "rolling_ic.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    # ── Scalar-bracket (crypto) event-level RPS branch (ADR-021 PR-3a) ──────

    def _partition_incomplete(
        self,
        db: Any,
        eid: str,
        model_id: str,
        model_version: int,
        domain: str,
    ) -> bool:
        """True only when the event provably still has unsettled legs.

        FAILS OPEN by design: any error, missing row, or zero-leg answer returns
        False so the caller proceeds down the normal path. A false negative costs
        one redundant read (the status quo); a false positive would silently drop
        a measurement, and this subscriber exists to produce measurements.

        LOAD-BEARING ORDERING INVARIANT (panel review, 2026-07-31): this COUNT must
        observe the settlement that triggered the callback. It does, because
        ``SettlementBus.publish`` dispatches subscribers SYNCHRONOUSLY in
        subscription order and ``factory.py`` subscribes ``AlphaEventLedger``
        (which commits ``mark_settled``) BEFORE this subscriber. Reverse that order
        and the last leg's COUNT misses its own settlement, this returns True, the
        event is skipped, nothing memoises it, and nothing ever re-triggers — a
        silent permanent starvation. ``test_ledger_is_subscribed_before_scoreboard``
        fails if anyone swaps them.
        """
        try:
            rows = db.fetch_all_dicts(
                _EVENT_PARTITION_SETTLED, (eid, model_id, model_version, domain)
            )
        except Exception:  # noqa: BLE001 - never block scoring on the pre-filter
            logger.debug("scoreboard pre-filter failed for %s; proceeding", eid, exc_info=True)
            return False
        if not rows:
            return False
        legs = int(rows[0].get("legs") or 0)
        settled = int(rows[0].get("settled") or 0)
        if legs <= 0:
            return False
        return settled < legs

    def _on_settlement_scalar(
        self,
        event: SettlementEvent,
        db: _DbLike,
        domain: str,
        model_id: str,
        model_version: int,
    ) -> None:
        """Compute + persist an event-level RPS series point for a scalar-bracket
        (crypto) settlement. Reached only after the shared gates (backtest, replay
        dedup, identity, db) pass. Fail-soft via the ``on_settlement`` wrapper.

        Batch-by-event: every bracket of one partition settles ~together, so a
        naive recompute-per-settlement would re-score the same completed event
        once per co-settling bracket. We dedup on the SETTLING event's id — already
        scored ⇒ skip — and only write a point (+ mark the event done) when the
        settling event is itself newly complete (other events driving ``n_events``
        must not write a point for an unrelated, still-partial settlement).
        """
        from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

        # The per-event dedup relies on the settling event's ``contract_id``
        # producing the SAME ``scalar_bracket_event_id`` as the signal-path
        # ``contract_id`` did when the ledger row's ``event_ticker`` was stamped
        # (both flow unchanged signal → position → settlement). The PG integration
        # test exercises that the two keys match.
        cid = getattr(event, "contract_id", "") or ""
        try:
            eid = scalar_bracket_event_id(cid)
        except Exception:  # pragma: no cover - classifier guard
            eid = None
        if eid is None:
            # Not a recognised scalar-bracket leg — it does not belong to the RPS
            # scoreboard (e.g. a non-bracket crypto contract). Skip cleanly.
            return
        if eid in self._scored_events:
            logger.debug("scoreboard scalar: event %s already scored — skip recompute", eid)
            return
        if self._partition_incomplete(db, eid, model_id, model_version, domain):
            logger.debug("scoreboard scalar: event %s partition incomplete — skip read", eid)
            self.skipped_incomplete_partition += 1
            return

        rows = db.fetch_all_dicts(
            _SCALAR_LEDGER_SELECT,
            (
                model_id,
                model_version,
                domain,
                model_id,
                model_version,
                domain,
                int(self._config.scalar_window_events),
            ),
        )
        if not rows:
            return

        result = compute_scalar_bracket_scoreboard(
            rows,
            model_id=model_id,
            model_version=model_version,
            domain=domain,
            config=self._config,
        )
        if result.n_events < 1:
            return  # no complete partition yet — wait for the event to finish.

        scored = {str(s) for s in (result.health.get("scored_event_ids") or ())}
        if eid not in scored:
            # n_events>0 was driven by OTHER (already-complete) events, not this
            # settlement's partition — don't write a redundant point for an
            # unrelated settlement, and don't mark this still-partial event done.
            return

        result.health.update(self.worker_health())
        result.health["scoreboard_skipped_no_identity"] = self.skipped_no_identity
        result.health["scoreboard_skipped_backtest"] = self.skipped_backtest
        result.health.update(self._ledger_health(model_id, model_version))
        # How many scored forecasts the book actually traded. A series whose
        # cohort was never acted on measures forecast skill, not a working book —
        # crypto ran 48 days in exactly that state and no series said so.
        result.health.update(self._acted_counts(rows, event_key="scalar_bracket_event_id"))
        if self._ledger is not None:
            result.health["ledger_skipped_missing_identity"] = getattr(
                self._ledger, "skipped_missing_identity", None
            )
            result.health["ledger_unmatched_settlements"] = getattr(
                self._ledger, "unmatched_settlements", None
            )

        self._persist_scalar_series(db, result)
        self._append_sidecar(result.domain, scalar_bracket_sidecar_record(result))
        self._scored_events.update(scored)
        self.computed += 1
        self.last_scalar_result = result
        n_incomplete = int(result.health.get("n_incomplete_events") or 0)
        n_uncalibrated = int(result.health.get("n_uncalibrated_events") or 0)
        logger.info(
            "scoreboard %s v%s domain=%s: RPS n_events=%d rps=%s top1=%s (baseline=%s) "
            "brier_diag=%s n_incomplete=%d n_uncalibrated=%d market_rps=%s rps_skill=%s "
            "n_market_events=%d",
            model_id,
            model_version,
            domain,
            result.n_events,
            _fmt(result.rps),
            _fmt(result.top1_hit_rate),
            _fmt(result.top1_baseline),
            _fmt(result.brier),
            n_incomplete,
            n_uncalibrated,
            _fmt(result.market_rps),
            _fmt(result.rps_skill),
            result.n_market_events,
        )
        if n_incomplete > 0:
            # Void-exclusion visibility (panel review): partitions with a
            # never-settled (void/cancel/expire-without-resolve) leg are dropped
            # PERPETUALLY — a non-random exclusion. Surface a rising count loudly so
            # it is not silent. Expiry-based void handling is a tracked follow-up.
            logger.warning(
                "scoreboard %s v%s domain=%s: %d partition(s) EXCLUDED from RPS this "
                "window as incomplete (a never-settled bracket keeps its event "
                "perpetually excluded — void-exclusion bias). n_events scored=%d",
                model_id,
                model_version,
                domain,
                n_incomplete,
                result.n_events,
            )

    def _persist_scalar_series(self, db: _DbLike, result: ScalarBracketResult) -> None:
        """Persist an RPS series row (migration-040 columns). ``n_observations`` =
        n_events (the honest RPS denominator); ``rank_ic`` NULL; brier/calibration_mae
        carry the per-bracket DIAGNOSTIC. Every value is coerced via ``_py`` so a
        numpy scalar never reaches the psycopg2 driver.

        Small-sample guard (ADR-021 Phase-2 PR-B): the RPS CI is guarded by
        ``n_events`` (the EVENT count — the honest resampling unit, never bracket
        rows), so an RPS interval over too few partitions is written NULL and
        ``low_sample`` is set."""
        rps_lo, rps_hi, low_sample = guard_small_sample(
            result.n_events, result.rps_ci_low, result.rps_ci_high, self._config.small_sample
        )
        result.health["low_sample"] = low_sample
        db.execute(
            _SCALAR_SERIES_INSERT,
            tuple(
                _py(v)
                for v in (
                    result.model_id,
                    result.model_version,
                    result.domain,
                    result.horizon_bucket,
                    result.window_days,
                    None,  # regime_id — aggregate across regimes (per-regime: future)
                    result.n_events,  # n_observations := events (the RPS denominator)
                    None,  # rank_ic — degenerate for a partition
                    result.brier,  # per-bracket DIAGNOSTIC, not the headline
                    result.ece,  # calibration_mae := per-bracket ECE diagnostic
                    result.metric_kind,  # 'rps'
                    result.rps,
                    rps_lo,
                    rps_hi,
                    result.top1_hit_rate,
                    result.top1_baseline,
                    result.n_events,
                    # Market-relative sidecar (migration 049): NULL when no
                    # market-eligible events — never a fabricated 0.
                    result.market_rps,
                    result.rps_skill,
                    low_sample,
                    result.window_anchor,
                    result.computed_at,
                )
            ),
        )

    # ── Weather CRPS-over-the-ladder branch (ADR-021 #52-weather) ───────────

    def _on_settlement_crps(
        self,
        event: SettlementEvent,
        db: _DbLike,
        domain: str,
        model_id: str,
        model_version: int,
    ) -> None:
        """Compute + persist an event-level CRPS series point for a weather (cumulative
        threshold-ladder) settlement. Reached only after the shared gates (backtest,
        replay dedup, identity, db). Fail-soft via the ``on_settlement`` wrapper.

        Event-driven + per-metric (mirrors ``_on_settlement_scalar``): a weather contract
        belongs to ONE metric family (its ``contract_type``), and its ``event_ticker`` is
        the per-(city, date, family) key, so each settling leg recomputes ONLY that
        family's series (degrees and inches never share a point). We dedup on the settling
        event's id (already-scored ⇒ skip) and write a point only when the settling event
        is itself newly complete — a still-partial settlement riding ``n_events`` from
        OTHER complete events must not write a premature/redundant point.
        """
        from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id
        from sibyl.domains.weather.parser import WeatherContractParser
        from sibyl.monitoring.weather_crps import (
            compute_weather_crps_scoreboard,
            weather_crps_sidecar_record,
        )

        cid = getattr(event, "contract_id", "") or ""
        try:
            meta = WeatherContractParser().parse(cid)
            eid = scalar_bracket_event_id(cid)
        except Exception:  # pragma: no cover - parser/classifier guard
            meta, eid = None, None
        metric = meta.contract_type if meta is not None else None
        if metric is None or eid is None:
            # Not a recognised weather ladder leg (e.g. a wind contract we don't score).
            return
        if eid in self._scored_events:
            logger.debug("scoreboard crps: event %s already scored — skip recompute", eid)
            return
        if self._partition_incomplete(db, eid, model_id, model_version, domain):
            logger.debug("scoreboard crps: event %s partition incomplete — skip read", eid)
            self.skipped_incomplete_partition += 1
            return

        rows = db.fetch_all_dicts(
            _CRPS_LEDGER_SELECT,
            (
                model_id,
                model_version,
                domain,
                model_id,
                model_version,
                domain,
                int(self._config.scalar_window_events),
            ),
        )
        if not rows:
            return

        result = compute_weather_crps_scoreboard(
            rows,
            model_id=model_id,
            model_version=model_version,
            domain=domain,
            metric=metric,
            window_days=self._config.window_days,
            bootstrap_n=self._config.bootstrap_n,
            bootstrap_seed=self._config.bootstrap_seed,
            confidence=self._config.confidence,
            n_bins=self._config.n_bins,
        )
        if result.n_events < self._config.min_observations:
            # OBSERVABILITY (2026-07-13): this early-return is why weather sat at
            # "settled but unscored" for 355 events with NO visible reason — the
            # diagnostic health counters were only logged AFTER the persist below,
            # which is never reached when n_events==0. Surface them HERE so a
            # zero-scored cohort is never silent again. Confirmed root cause: the
            # weather model emits an INCOHERENT exceedance CDF across the ladder
            # (e.g. P(high>93.5)=0.62 > P(high>91.5)=0.32 — impossible), so
            # compute_weather_crps_scoreboard correctly rejects every event as
            # n_incoherent. The per-leg OUTCOMES are coherent (B=below/T=above,
            # verified against realized_value); it is the model's per-contract
            # PROBABILITIES that are non-monotone. Fixing the model's CDF
            # coherence is a scoped follow-up — NOT rushed, since scoring an
            # incoherent CDF would publish WRONG CRPS (worse than empty).
            if rows:
                h = result.health or {}
                logger.warning(
                    "scoreboard crps: %s v%s %s/%s fetched %d ledger row(s) but "
                    "scored %d event(s) (< min_observations=%d) — no point "
                    "written. health: incoherent=%s incomplete=%s "
                    "unparseable_rows=%s legs_scored=%s. (incoherent = model CDF "
                    "non-monotone; see the 2026-07-13 weather-CRPS follow-up)",
                    model_id,
                    model_version,
                    domain,
                    metric,
                    len(rows),
                    result.n_events,
                    self._config.min_observations,
                    h.get("n_incoherent_events"),
                    h.get("n_incomplete_events"),
                    h.get("n_unparseable_rows"),
                    h.get("n_legs_scored"),
                )
            return  # no complete coherent ladder for this family yet.

        scored = {str(s) for s in (result.health.get("scored_event_ids") or ())}
        if eid not in scored:
            # n_events>0 was driven by OTHER (already-complete) events, not this
            # settlement — don't write a redundant point or mark this event done.
            return

        result.health.update(self.worker_health())
        result.health["scoreboard_skipped_no_identity"] = self.skipped_no_identity
        result.health["scoreboard_skipped_backtest"] = self.skipped_backtest
        result.health.update(self._ledger_health(model_id, model_version))
        # How many scored forecasts the book actually traded. A series whose
        # cohort was never acted on measures forecast skill, not a working book —
        # crypto ran 48 days in exactly that state and no series said so.
        result.health.update(self._acted_counts(rows, event_key="scalar_bracket_event_id"))
        if self._ledger is not None:
            result.health["ledger_skipped_missing_identity"] = getattr(
                self._ledger, "skipped_missing_identity", None
            )
            result.health["ledger_unmatched_settlements"] = getattr(
                self._ledger, "unmatched_settlements", None
            )

        self._persist_crps_series(db, result)
        self._append_sidecar(result.domain, weather_crps_sidecar_record(result))
        self._scored_events.update(scored)
        self.computed += 1
        n_fallback = int(result.health.get("n_fallback_y") or 0)
        n_incomplete = int(result.health.get("n_incomplete_events") or 0)
        logger.info(
            "scoreboard %s v%s domain=%s metric=%s: CRPS n_events=%d crps=%s (%s) "
            "fallback_y=%d brier_diag=%s n_incomplete=%d",
            model_id,
            model_version,
            domain,
            metric,
            result.n_events,
            _fmt(result.crps),
            result.units,
            n_fallback,
            _fmt(result.brier),
            n_incomplete,
        )
        if n_incomplete > 0:
            # Non-random exclusion visibility (panel review, mirrors the scalar branch):
            # an event with a never-settling leg is dropped from CRPS perpetually.
            logger.warning(
                "scoreboard %s v%s domain=%s metric=%s: %d weather event(s) EXCLUDED "
                "from CRPS this window as incomplete (a never-settled leg keeps its "
                "event perpetually excluded). n_events scored=%d",
                model_id,
                model_version,
                domain,
                metric,
                n_incomplete,
                result.n_events,
            )

    def _persist_crps_series(self, db: _DbLike, result: WeatherCrpsResult) -> None:
        """Persist a CRPS series row (migration-046 ``crps`` columns). ``n_observations``
        := n_events (the CRPS denominator); ``rank_ic`` NULL (a CDF forecast has no single
        IC); brier/calibration_mae carry the per-leg DIAGNOSTIC; ``metric`` discriminates
        the family in the natural key. Small-sample guard on n_events; every value
        coerced via ``_py`` so a numpy scalar never reaches the psycopg2 driver."""
        crps_lo, crps_hi, low_sample = guard_small_sample(
            result.n_events, result.crps_ci_low, result.crps_ci_high, self._config.small_sample
        )
        result.health["low_sample"] = low_sample
        db.execute(
            _CRPS_SERIES_INSERT,
            tuple(
                _py(v)
                for v in (
                    result.model_id,
                    result.model_version,
                    result.domain,
                    result.horizon_bucket,
                    result.window_days,
                    None,  # regime_id — aggregate across regimes (per-regime: future)
                    result.metric,  # per-metric natural-key discriminator (migration 046)
                    result.n_events,  # n_observations := events (the CRPS denominator)
                    None,  # rank_ic — degenerate for a CDF forecast
                    result.brier,  # per-leg DIAGNOSTIC, not the headline
                    result.ece,  # calibration_mae := per-leg ECE diagnostic
                    result.metric_kind,  # 'crps'
                    result.crps,
                    crps_lo,
                    crps_hi,
                    result.n_events,
                    low_sample,
                    result.window_anchor,
                    result.computed_at,
                )
            ),
        )


def _py(v: Any) -> Any:
    """Coerce a numpy scalar to a native python scalar for psycopg2 / JSON.

    psycopg2 adapts by exact type, so an ``np.float64`` / ``np.int64`` is NOT
    recognised as ``float`` / ``int`` and renders as a literal repr into the SQL
    (a real bug the PG integration test surfaced). Pass-through for everything else.
    """
    if isinstance(v, np.floating):
        return float(v)
    if isinstance(v, np.integer):
        return int(v)
    return v


def _fmt(v: float | None) -> str:
    return f"{v:.4f}" if isinstance(v, float) else "n/a"
