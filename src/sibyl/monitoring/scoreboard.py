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
seen-set. The ``model_performance_series`` UNIQUE (… , computed_at) is the
DB-level backstop.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np

from sibyl.monitoring.scoreboard_metrics import (
    DEFAULT_BOOTSTRAP_N,
    DEFAULT_BOOTSTRAP_SEED,
    DEFAULT_CONFIDENCE,
    bootstrap_brier_ci,
    bootstrap_rank_ic_ci,
    brier_score,
    expected_calibration_error,
    log_loss,
    rank_ic,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sibyl.learning.settlement_bus import SettlementEvent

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
    # Domains the scoreboard is live for. PR-2 = NFL only; PR-3 fans out.
    domains: tuple[str, ...] = ("nfl",)
    # Bootstrap CI controls (config-driven per the promote spec; seed documented
    # so the CI is reproducible).
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED
    confidence: float = DEFAULT_CONFIDENCE
    n_bins: int = 10
    # Minimum settled predictions before a series point is written at all.
    min_observations: int = 1
    # NFL does not yet stamp a horizon bucket (PR-3); the aggregate row uses this.
    horizon_bucket: str = "all"
    # Where the JSONL sidecar tree lives (overridable for tests).
    data_root: Path = field(default_factory=lambda: _REPO_ROOT / "data")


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

        mkt = r.get("market_price_cents")
        if mkt is not None:
            edges.append(100.0 * prob_f - float(mkt))

        # Executed (filled) — gross P&L present.
        gross = r.get("gross_pnl_cents")
        if gross is not None:
            n_executed += 1
            gross_f = float(gross)
            exec_win.append(1.0 if gross_f > 0 else 0.0)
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


# ── Subscriber (DB I/O + bus glue) ─────────────────────────────────────────


_LEDGER_SELECT = (
    "SELECT predicted_prob, outcome, side_known, market_price_cents, edge_cents, "
    "gross_pnl_cents, cost_cents, realized_pnl_cents, contract_id, settled_at, "
    "horizon_bucket "
    "FROM alpha_event_ledger "
    "WHERE model_id = %s AND model_version = %s AND domain = %s "
    "AND settled_at IS NOT NULL "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND settled_at >= %s "
    "ORDER BY settled_at"
)

# Append-only longitudinal series (panel review #1118 finding (b)): the natural
# key INCLUDES ``computed_at`` (migration 039), so each settlement's recompute is
# a NEW row — the series GROWS one point per settlement, by design (that is the
# "longitudinal" in the table name). ``DO NOTHING`` is therefore NOT
# first-write-wins freezing; it is purely the replay-collision backstop for the
# vanishingly-rare case of two settlements producing a microsecond-identical
# ``computed_at`` (the 11x economics double-count class). At NFL volume
# (~hundreds of settlements/season) the monotonic growth is negligible; a
# higher-volume domain in PR-3 may want a retention/rollup policy.
_SERIES_INSERT = (
    "INSERT INTO model_performance_series ("
    "model_id, model_version, domain, horizon_bucket, window_days, regime_id, "
    "n_observations, rank_ic, rank_ic_ci_low, rank_ic_ci_high, "
    "brier, brier_ci_low, brier_ci_high, log_loss, calibration_mae, hit_rate, "
    "edge_vs_market, realized_return_after_costs, metric_kind, computed_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT ON CONSTRAINT model_performance_series_natural_key DO NOTHING"
)


class ScoreboardSubscriber:
    """Settlement-bus subscriber that computes + persists the quality series.

    Best-effort by construction: a ``None`` / unavailable DB or any failure
    degrades to a logged no-op so the settle path is never blocked. ``db``
    defaults to the shared pool; tests inject a fake implementing
    :class:`_DbLike`.
    """

    def __init__(
        self,
        db: _DbLike | None = None,
        *,
        config: ScoreboardConfig | None = None,
        ledger: Any | None = None,
    ) -> None:
        self._db_explicit = db
        self._config = config or ScoreboardConfig()
        # Optional handle to the settlement-side AlphaEventLedger so the scoreboard
        # can surface ITS health counters (skipped_missing_identity /
        # unmatched_settlements) in the output — a biased denominator must be
        # visible (panel order). None when not wired (counters just omitted).
        self._ledger = ledger
        self._seen: set[str] = set()  # replay dedup (contract|settled_at|prediction_id)
        # Health counters (panel: a biased denominator must be visible).
        self.skipped_no_identity = 0  # settlements with no model_id/version to attribute
        self.skipped_backtest = 0
        self.computed = 0
        self.last_result: ScoreboardResult | None = None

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
        if domain not in self._config.domains:
            return  # PR-2: NFL only; other domains fan out in PR-3.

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

        cutoff = datetime.now(UTC) - timedelta(days=self._config.window_days)
        rows = db.fetch_all_dicts(
            _LEDGER_SELECT,
            (str(model_id), int(model_version), domain, cutoff),
        )
        n_settled = len(rows)
        if n_settled < self._config.min_observations:
            logger.debug(
                "ScoreboardSubscriber: only %d settled rows for %s v%s (<%d) — no point",
                n_settled,
                model_id,
                model_version,
                self._config.min_observations,
            )
            return

        result = compute_scoreboard(
            rows,
            model_id=str(model_id),
            model_version=int(model_version),
            domain=domain,
            config=self._config,
            metric_kind="brier",  # NFL is binary
        )
        # Surface the ledger-health counters alongside the cohort sizes so a
        # biased denominator is visible (panel order). The scoreboard's own
        # skipped/backtest counters plus the settlement-side ledger's
        # skipped_missing_identity / unmatched_settlements (when wired).
        result.health["window_days"] = self._config.window_days
        result.health["scoreboard_skipped_no_identity"] = self.skipped_no_identity
        result.health["scoreboard_skipped_backtest"] = self.skipped_backtest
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

    def _persist_series(self, db: _DbLike, result: ScoreboardResult) -> None:
        s = result.signal
        e = result.executed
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
                    s.rank_ic_ci_low,
                    s.rank_ic_ci_high,
                    s.brier,
                    s.brier_ci_low,
                    s.brier_ci_high,
                    s.log_loss,
                    s.ece,
                    s.hit_rate,
                    s.edge_vs_market,
                    e.realized_return_net,
                    result.metric_kind,
                    result.computed_at,
                )
            ),
        )

    def _write_sidecar(self, result: ScoreboardResult) -> None:
        """Append the portal-parseable headline to data/<domain>/rolling_ic.jsonl."""
        path = self._config.data_root / result.domain / "rolling_ic.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(sidecar_record(result))
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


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
