#!/usr/bin/env python3
"""Verify the warm R worker's heavy-stats libraries (Thread C activation).

Pings the R worker, prints the ``rugarch`` / ``copula`` / ``urca`` availability
flags, and — for each library that reports available — runs one real round-trip
with synthetic data so an operator can confirm the method actually computes
(not just that the package imports). Companion to
``docs/runbooks/r_worker_stats_libs.md``.

This is the gmk post-``renv::install`` acceptance check. It is fail-soft by
design: a missing library is reported and SKIPPED, not failed — the Python
callers (``risk.stress_scenarios``, ``trading.garch_vol``,
``risk.tail_risk``) all keep a pure-Python fallback, so "not available" is a
valid steady state, just not the activated one.

Usage (on gmk, renv-restored)::

    uv run python scripts/verify_r_worker_libs.py

Dev box (no renv; uses the user R library)::

    SIBYL_RWORKER_VANILLA=1 uv run python scripts/verify_r_worker_libs.py

Exit code: 0 if the worker pinged and every *available* method round-tripped;
1 if the worker is unreachable or an available method raised. ``--require``
makes named libraries mandatory (a missing one then exits 1) — use it in the
runbook's final gate once you intend the libraries to be live.
"""

from __future__ import annotations

import argparse
import sys

import numpy as np


def _synthetic_returns(n: int = 600) -> list[float]:
    """A stationary, mildly heteroskedastic return series for GARCH."""
    rng = np.random.default_rng(7)
    # AR(1) vol with Gaussian innovations — enough structure for rugarch to fit.
    vol = np.empty(n)
    vol[0] = 0.01
    eps = rng.standard_normal(n)
    for t in range(1, n):
        vol[t] = np.sqrt(1e-6 + 0.05 * (vol[t - 1] * eps[t - 1]) ** 2 + 0.90 * vol[t - 1] ** 2)
    return (vol * eps).tolist()


def _synthetic_matrix(n: int = 250) -> list[list[float]]:
    """Two correlated return columns for the t-copula fit."""
    rng = np.random.default_rng(11)
    z = rng.standard_normal((n, 2))
    # Inject correlation so the copula has dependence to estimate.
    z[:, 1] = 0.6 * z[:, 0] + np.sqrt(1 - 0.36) * z[:, 1]
    return (0.01 * z).tolist()


def _synthetic_cointegrated() -> tuple[list[float], list[float]]:
    """A cointegrated pair: y = 2x + stationary noise (random walk x)."""
    rng = np.random.default_rng(13)
    n = 300
    x = np.cumsum(rng.standard_normal(n)) + 100.0
    y = 2.0 * x + rng.standard_normal(n)  # stationary residual ⇒ cointegrated
    return x.tolist(), y.tolist()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--vanilla",
        action="store_true",
        help="Force --vanilla R (skip renv; use the user library). Dev only.",
    )
    parser.add_argument(
        "--require",
        default="",
        help="Comma-separated libs that MUST be available (e.g. rugarch,copula,urca). "
        "A required-but-missing lib makes this exit 1.",
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="Per-call timeout (s).")
    args = parser.parse_args()

    required = {s.strip() for s in args.require.split(",") if s.strip()}

    try:
        from sibyl.ipc.r_bridge import RBridge, RWorkerError, RWorkerUnavailable
    except ImportError as exc:  # pragma: no cover - import guard
        print(f"FAIL: cannot import RBridge: {exc}", file=sys.stderr)
        return 1

    try:
        bridge = RBridge(vanilla=True if args.vanilla else None)
    except RWorkerUnavailable as exc:
        print(f"FAIL: R worker unavailable (is Rscript on PATH?): {exc}", file=sys.stderr)
        return 1

    failures: list[str] = []
    try:
        try:
            ping = bridge.request("ping", timeout=args.timeout)
        except (RWorkerError, RWorkerUnavailable) as exc:
            print(f"FAIL: ping failed — worker did not start cleanly: {exc}", file=sys.stderr)
            return 1

        methods = ping.get("methods", [])
        avail = {
            "rugarch": bool(ping.get("rugarch_available")),
            "copula": bool(ping.get("copula_available")),
            "urca": bool(ping.get("urca_available")),
        }
        print(f"ping OK  evd={ping.get('evd_version')}  methods={methods}")
        for lib, ok in avail.items():
            print(f"  {lib:8s} available={ok}")

        # ── per-library round-trips (only when the lib reports available) ──
        def _check(lib: str, label: str, fn) -> None:
            if not avail[lib]:
                hint = f"renv::install('{lib}')"
                if lib in required:
                    failures.append(f"{lib} REQUIRED but not available (run {hint} on host)")
                    print(f"  {label}: MISSING (required) — {hint}")
                else:
                    print(f"  {label}: SKIP (not installed) — {hint}")
                return
            try:
                out = fn()
                print(f"  {label}: PASS — {out}")
            except (RWorkerError, RWorkerUnavailable) as exc:
                failures.append(f"{label}: {exc}")
                print(f"  {label}: FAIL — {exc}")

        # Call request() directly (not the wrappers) so --timeout is honored —
        # rugarch's quasi-ML fit can exceed the wrappers' 30s default. Param
        # shapes mirror the wrappers exactly (r_bridge.py fit_* methods).
        def _garch() -> dict[str, object]:
            r = bridge.request("fit_garch", {"returns": _synthetic_returns()}, timeout=args.timeout)
            return {k: r.get(k) for k in ("omega", "alpha", "beta", "converged")}

        def _copula() -> dict[str, object]:
            r = bridge.request(
                "fit_copula", {"returns_matrix": _synthetic_matrix()}, timeout=args.timeout
            )
            return {"nu": r.get("nu")}

        def _coint() -> dict[str, object]:
            s1, s2 = _synthetic_cointegrated()
            r = bridge.request(
                "fit_cointegration", {"series1": s1, "series2": s2}, timeout=args.timeout
            )
            return {k: r.get(k) for k in ("hedge_ratio", "cointegrated")}

        print("round-trips:")
        _check("rugarch", "fit_garch", _garch)
        _check("copula", "fit_copula", _copula)
        _check("urca", "fit_cointegration", _coint)
    finally:
        bridge.close()

    if failures:
        print(f"\n{len(failures)} problem(s):", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1
    print("\nOK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
