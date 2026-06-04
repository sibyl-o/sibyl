"""Risk-lens dashboard panel — surface three pieces of risk substrate that
were live but had zero dashboard visibility (plan increment 4).

1. **D4 P&L attribution** — the OCaml trader publishes a Greeks-decomposed P&L
   (``pnl_attribution.json`` via IPC): how much of the book's P&L is theta-carry
   vs directional (delta/gamma) vs vol (vega). Read it back through
   :meth:`DXBridge.read_pnl_attribution`. Populated only once the OCaml trader
   writes an attribution (e.g. at a daily boundary); empty/stub otherwise.

2. **B2 drift de-lever (armed status)** — every domain's ``predict_full`` emits a
   ``drift_scale`` (>= 1.0) that shrinks Kelly sizing under feature drift
   (:mod:`sibyl.monitoring.drift_scale`). That scale is a per-prediction hot-path
   input — it is *not* persisted (logging it on every predict would be unbounded
   I/O on the trader path). What *is* readable, and what an operator actually
   wants, is whether the de-lever is **armed** per production model: does the
   model ship a ``psi_reference.npz`` (set by its trainer), how many features
   does the reference cover, and what is the de-lever envelope. So this section
   reports armed-status per production model, not a live scalar.

3. **Copula tail stress (observability)** — :meth:`StressScenarioGenerator.copula_scenarios`
   can draw a Student-t copula (fat joint tails) via the R worker instead of the
   Gaussian copula. CVaRGate is *univariate* EVT, so there is no clean place to
   gate trading on a *multivariate* copula — instead we publish it as an
   observability metric: run both copulas on a recent liquid-ETF return matrix
   and report the equal-weight-portfolio worst-case + 5% CVaR under each, plus
   the t-copula df. The t-copula tail should be fatter (more negative CVaR);
   the ratio is the "tail widening" the Gaussian assumption misses. **No trading
   behaviour changes** — Gaussian is the fallback when R is down.

Endpoint: ``/api/portal/risk-lens`` in ``portal_routes.py``. Each section
soft-fails to a status/empty result so one broken source never blanks the page,
mirroring ``futures_panel.FuturesPanelReader``.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Drift de-lever envelope — must match the defaults in
# sibyl.monitoring.drift_scale.drift_scale_for (floor=1.0, cap=2.0) and the
# PSI bands in psi_monitor (stable < 0.10, significant >= 0.25). Surfaced so the
# operator sees the de-lever ceiling without reading the source.
_DRIFT_FLOOR = 1.0
_DRIFT_CAP = 2.0
_PSI_STABLE = 0.10
_PSI_SIGNIFICANT = 0.25

# Copula observability defaults. A small, diversified, highly-liquid ETF basket
# (equity / small-cap / long-bond / gold / credit) — chosen so the joint-tail
# structure is economically meaningful and the names are almost always present
# in the equities price store. Overridable via the reader constructor.
_DEFAULT_COPULA_BASKET = ("SPY", "QQQ", "IWM", "TLT", "GLD", "HYG")
_COPULA_LOOKBACK_DAYS = 180  # calendar; ~120 trading days
_COPULA_N_SCENARIOS = 2000
_COPULA_CACHE_TTL_S = 600.0  # the t-copula R fit is heavier than a file read

# Module-level TTL cache for the copula section only (keyed by basket+lookback).
# A plain monotonic-timestamped tuple; the dashboard polls every 60s but the
# copula metric is stable over minutes, so recomputing each poll would waste an
# R round-trip. Other sections are cheap file reads and aren't cached.
_copula_cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}


@dataclass
class RiskLensPayload:
    """The complete /api/portal/risk-lens payload, ready to render."""

    pnl_attribution: dict[str, Any] = field(default_factory=dict)
    drift_scale: dict[str, Any] = field(default_factory=dict)
    copula_stress: dict[str, Any] = field(default_factory=dict)
    generated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pnl_attribution": self.pnl_attribution,
            "drift_scale": self.drift_scale,
            "copula_stress": self.copula_stress,
            "generated_at": self.generated_at,
        }


class RiskLensPanelReader:
    """Reads + aggregates the three risk-substrate sources into one payload.

    Each section soft-fails to a ``{"status": ...}`` result with a human-readable
    detail rather than raising, so a single missing source (no IPC attribution
    yet, no price store, R worker down) doesn't blank the whole page.
    """

    def __init__(
        self,
        project_root: Path,
        *,
        ipc_dir: str | None = None,
        copula_basket: tuple[str, ...] = _DEFAULT_COPULA_BASKET,
        now: datetime | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        self._ipc_dir = ipc_dir
        self._copula_basket = copula_basket
        self._now = now or datetime.now(UTC)

    # ── D4: Greeks-decomposed P&L attribution ─────────────────────

    def read_pnl_attribution(self) -> dict[str, Any]:
        """Read the OCaml trader's Greeks-decomposed P&L (ADR-012 D4).

        Returns ``{"status": "no_attribution"}`` until the OCaml DX trader writes
        ``pnl_attribution.json`` (e.g. at a daily boundary). All values in cents.
        """
        try:
            from sibyl.ipc.bridge import DXBridge

            bridge = DXBridge(self._ipc_dir) if self._ipc_dir else DXBridge()
            attr = bridge.read_pnl_attribution()
        except Exception as exc:  # noqa: BLE001 — IPC dir perms / missing dir
            return {"status": "error", "detail": str(exc)}
        if attr is None:
            return {
                "status": "no_attribution",
                "detail": (
                    "pnl_attribution.json not present. The OCaml DX trader "
                    "publishes a Greeks-decomposed P&L at a daily boundary; "
                    "this populates once it has."
                ),
            }
        # Per-component (this period) + cumulative; mirror the IPC dataclass.
        return {
            "status": "ok",
            "date": attr.date,
            "updated_at": attr.updated_at,
            "n_days": attr.n_days,
            "total_pnl_cents": attr.total_pnl_cents,
            "components": {
                "theta": attr.theta_pnl_cents,
                "delta": attr.delta_pnl_cents,
                "gamma": attr.gamma_pnl_cents,
                "vega": attr.vega_pnl_cents,
                "residual": attr.residual_cents,
            },
            "cumulative": {
                "theta": attr.cumulative_theta_cents,
                "delta": attr.cumulative_delta_cents,
                "gamma": attr.cumulative_gamma_cents,
                "vega": attr.cumulative_vega_cents,
            },
        }

    # ── B2: feature-drift de-lever (armed status per prod model) ──

    def read_drift_scale(self) -> dict[str, Any]:
        """Report whether the B2 drift de-lever is *armed* per production model.

        Armed == the model ships a ``psi_reference.npz`` (its trainer called
        ``save_psi_reference``). The live ``drift_scale`` is a per-prediction
        Kelly input and isn't persisted, so we surface the arming + envelope, not
        a live scalar. Fail-soft to a status when the registry can't be read.
        """
        try:
            from sibyl.models.registry import ModelRegistry
            from sibyl.monitoring.psi_monitor import load_psi_monitor
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "detail": str(exc), "models": []}
        try:
            registry = ModelRegistry()
            prod = registry.list_all(status="production")
        except Exception as exc:  # noqa: BLE001 — backend init / PG down
            return {"status": "error", "detail": str(exc), "models": []}

        models: list[dict[str, Any]] = []
        armed_count = 0
        for entry in prod:
            model_dir = Path(entry.path)
            if not model_dir.is_absolute():
                model_dir = self.project_root / model_dir
            armed = False
            n_ref_features: int | None = None
            try:
                monitor = load_psi_monitor(model_dir)
                # has_reference is a @property (bool), not a method.
                if monitor is not None and monitor.has_reference:
                    armed = True
                    n_ref_features = _reference_feature_count(monitor)
            except Exception:  # noqa: BLE001 — corrupt/absent .npz
                armed = False
            if armed:
                armed_count += 1
            models.append(
                {
                    "domain": entry.domain,
                    "model_id": entry.model_id,
                    "armed": armed,
                    "n_reference_features": n_ref_features,
                    "n_model_features": entry.n_features,
                }
            )
        models.sort(key=lambda m: m["domain"])
        return {
            "status": "ok",
            "armed_count": armed_count,
            "total_count": len(models),
            "envelope": {
                "floor": _DRIFT_FLOOR,
                "cap": _DRIFT_CAP,
                "psi_stable": _PSI_STABLE,
                "psi_significant": _PSI_SIGNIFICANT,
            },
            "models": models,
            "note": (
                "drift_scale is a per-prediction Kelly de-lever (>= 1.0), not a "
                "persisted scalar; this shows which production models have the "
                "PSI reference that arms it."
            ),
        }

    # ── Copula tail stress (observability metric) ─────────────────

    def read_copula_stress(self) -> dict[str, Any]:
        """t-copula vs Gaussian-copula portfolio tail stress (observability).

        Cached for ``_COPULA_CACHE_TTL_S`` because the t-copula fit is an R
        round-trip. Returns ``{"status": "data_unavailable"}`` when fewer than two
        basket names have enough price history (the local checkout usually lacks
        the equities price store; gmk has it).
        """
        cache_key = (self._copula_basket, _COPULA_LOOKBACK_DAYS)
        cached = _copula_cache.get(cache_key)
        if cached is not None and (time.monotonic() - cached[0]) < _COPULA_CACHE_TTL_S:
            return cached[1]
        result = self._compute_copula_stress()
        # Only cache successful computations — keep retrying on transient empties.
        if result.get("status") == "ok":
            _copula_cache[cache_key] = (time.monotonic(), result)
        return result

    def _compute_copula_stress(self) -> dict[str, Any]:
        try:
            import numpy as np
            import pandas as pd

            from sibyl.domains.equities.data.store import EquityDataStore
            from sibyl.risk.stress_scenarios import StressScenarioGenerator
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "detail": str(exc)}

        start = self._now - pd.Timedelta(days=_COPULA_LOOKBACK_DAYS)
        store = EquityDataStore(str(self.project_root / "data" / "equities"))
        close_series: dict[str, Any] = {}
        for ticker in self._copula_basket:
            try:
                df = store.load_prices(ticker, start, self._now)
            except Exception:  # noqa: BLE001 — missing parquet for this name
                continue
            if df is None or df.empty or "close" not in df:
                continue
            s = df.set_index("date")["close"].astype(float)
            if len(s) >= 30:
                close_series[ticker] = s
        if len(close_series) < 2:
            return {
                "status": "data_unavailable",
                "detail": (
                    f"need >= 2 basket names with >= 30d history; got "
                    f"{len(close_series)} of {len(self._copula_basket)}. "
                    "(The equities price store is populated on gmk.)"
                ),
                "basket": list(self._copula_basket),
            }
        prices = pd.DataFrame(close_series).sort_index().dropna()
        returns = prices.pct_change().dropna().to_numpy()
        if returns.shape[0] < 30:
            return {
                "status": "data_unavailable",
                "detail": f"only {returns.shape[0]} aligned return days after join",
                "basket": list(close_series),
            }

        try:
            from sibyl.ipc.r_bridge import get_rbridge

            rbridge = get_rbridge()
        except Exception:  # noqa: BLE001
            rbridge = None

        gen = StressScenarioGenerator()
        try:
            gaussian = gen.copula_scenarios(returns, _COPULA_N_SCENARIOS, rbridge=None)
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "detail": f"gaussian copula draw failed: {exc}"}
        g_worst, g_cvar = _portfolio_tail(np, gaussian)

        # The Student-t copula needs the R worker to fit the df (nu). Without it,
        # ``copula_scenarios(..., rbridge=None)`` silently returns ANOTHER Gaussian
        # draw — so the old code reported that second Gaussian as the "t-copula"
        # row and a `tail_widening` that was pure draw-to-draw sampling noise. Only
        # compute + emit the t-copula block when R is actually available; otherwise
        # null it and flag the degradation so the UI shows "Gaussian only" rather
        # than a pseudo-distinct fat-tail result. 2026-06-03 fix.
        nu = _extract_copula_nu(gen, returns, rbridge, np) if rbridge is not None else None
        t_available = rbridge is not None and nu is not None
        t_block: dict[str, Any] | None = None
        widening: float | None = None
        if t_available:
            try:
                t_copula = gen.copula_scenarios(returns, _COPULA_N_SCENARIOS, rbridge=rbridge)
            except Exception as exc:  # noqa: BLE001
                t_available = False
                logger.debug("risk_lens: t-copula draw failed, Gaussian-only: %s", exc)
            else:
                t_worst, t_cvar = _portfolio_tail(np, t_copula)
                t_block = {"worst_case": t_worst, "cvar_5pct": t_cvar}
                # Both CVaRs are negative (losses); ratio > 1 => t-copula tail worse.
                if g_cvar is not None and t_cvar is not None and g_cvar < 0:
                    widening = round(t_cvar / g_cvar, 4)
        return {
            "status": "ok",
            "basket": list(close_series),
            "n_assets": returns.shape[1],
            "n_days": returns.shape[0],
            "r_available": t_available,
            "t_copula_available": t_available,
            "degraded_reason": (
                None
                if t_available
                else "R worker unavailable — Gaussian copula only (no Student-t comparison)"
            ),
            "t_copula_nu": nu,
            "gaussian": {"worst_case": g_worst, "cvar_5pct": g_cvar},
            "t_copula": t_block,
            "tail_widening": widening,
            "note": (
                "Equal-weight daily portfolio return under 2000 copula draws. "
                "Observability only — does not gate trading."
            ),
        }

    # ── composer ──────────────────────────────────────────────────

    def assemble(self) -> RiskLensPayload:
        t0 = time.time()
        payload = RiskLensPayload(generated_at=self._now.isoformat())
        try:
            payload.pnl_attribution = self.read_pnl_attribution()
        except Exception as exc:  # noqa: BLE001
            payload.pnl_attribution = {"status": "error", "detail": str(exc)}
        try:
            payload.drift_scale = self.read_drift_scale()
        except Exception as exc:  # noqa: BLE001
            payload.drift_scale = {"status": "error", "detail": str(exc), "models": []}
        try:
            payload.copula_stress = self.read_copula_stress()
        except Exception as exc:  # noqa: BLE001
            payload.copula_stress = {"status": "error", "detail": str(exc)}
        logger.debug("risk_lens.assemble: %.3fs", time.time() - t0)
        return payload


def _reference_feature_count(monitor: Any) -> int | None:
    """Best-effort count of features in a PSI monitor's reference distribution.

    FeaturePSIMonitor tracks its reference feature names in ``_feature_names``;
    prefer that, then fall back to a per-feature reference map. None when neither
    is present (the count is informational, not load-bearing).
    """
    names = getattr(monitor, "_feature_names", None)
    if isinstance(names, (list, tuple)) and names:
        return len(names)
    for attr in ("_reference", "reference", "_expected_fractions", "_bin_edges"):
        ref = getattr(monitor, attr, None)
        if isinstance(ref, dict) and ref:
            return len(ref)
    return None


def _portfolio_tail(np: Any, scenarios: list[Any]) -> tuple[float | None, float | None]:
    """Equal-weight portfolio worst-case + 5% CVaR over copula scenarios.

    Each scenario's ``returns`` is a per-asset vector; the equal-weight portfolio
    return is its mean. Worst-case = min; 5% CVaR = mean of the worst 5%.
    """
    if not scenarios:
        return None, None
    pr = np.array([float(np.asarray(s.returns, dtype=float).mean()) for s in scenarios])
    if pr.size == 0:
        return None, None
    worst = round(float(pr.min()), 6)
    k = max(1, int(pr.size * 0.05))
    cvar = round(float(np.sort(pr)[:k].mean()), 6)
    return worst, cvar


def _extract_copula_nu(gen: Any, returns: Any, rbridge: Any, np: Any) -> float | None:
    """Pull the t-copula degrees-of-freedom that the R fit found (or None)."""
    if rbridge is None:
        return None
    try:
        nu = gen._fit_t_copula_via_rbridge(np.asarray(returns, dtype=float), rbridge)
        return round(float(nu), 3) if nu is not None else None
    except Exception:  # noqa: BLE001
        return None
