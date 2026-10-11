"""Shadow-vs-production forecast parity — hunting the #35 class in every domain.

THE INCIDENT THIS ENCODES (#35, settled 2026-08-05): crypto's bracket ladder was
a pure ``lognormal_p_above(spot, vol, tte)`` with zero learned parameters while
the v18 density flag was off, so production and its shadow emitted numerically
identical forecasts for weeks — and the paired promotion gate auto-passed a
Δ≡0 non-inferiority the whole time. Every check keyed on LABELS (the
``(model_id, model_version)`` tuple), which differed; nothing asked whether the
NUMBERS differed. The gate comparators now refuse numerically identical sets
(``scoreboard_pairs.NUMERICAL_IDENTITY_REASON``); this probe is the detection
half — it sweeps ALL domains recording multiple identities and reports whether
the forecasts genuinely differ, so "sports/equities are model-driven" is a
measurement, not a belief.

Report-not-gate, and role-agnostic (panel 2026-08-05): the probe does NOT
assume "top two by volume = production + shadow" — a mid-week promotion or a
second shadow breaks that silently. It evaluates EVERY pair among the top
ranked identities and reports the domain's WORST pair: the most-alike pair is
the suspect one. Identity labels are ranks (a measurement), never roles (an
inference the probe cannot make).

Severity semantics (deliberate, panel-debated): numerically identical forecasts
are CRITICAL, not ERROR — the probe's instrument worked and measured a fire in
the SYSTEM's measurement layer. ERROR is reserved for the probe itself failing
(e.g. the pairs query timing out mid-incident).
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.doctor.probe import Finding, Severity, SkipProbe

_WINDOW_DAYS = 7
_MAX_BASE_ROWS = 5000  # bound the JOIN's base side BEFORE joining, not after
_MIN_PAIRS = 100
_MAX_IDENTITIES = 3  # rank by volume; evaluate all pairs among the top k
_QUERY_TIMEOUT_MS = 5000  # an incident diagnostic must never hang the responder
# CRITICAL requires the identical regime to SPAN time (panel: a clamp/fallback
# flap during a deploy can look identical for minutes; #35 persisted for weeks).
_MIN_CRITICAL_SPAN_H = 6.0
# Below this, indistinguishable — the #35 signature. Its observed residual
# reached 1.5e-6 (a per-artifact vol fallback), so the cutoff sits ABOVE that
# (else the live incident itself would have rendered WARN, not CRITICAL — the
# first draft of this constant made exactly that mistake and the residual
# regression test caught it).
_IDENTICAL_EPS = 1e-5
# Below this, suspiciously close — the gate guard's own floor; drift toward
# auto-pass territory should be visible here first.
_NEAR_EPS = 1e-4
# Distributional vacuity (panel: max-only bands let 4,999 identical pairs hide
# behind one 1e-3 outlier — partial vacuity IS the realistic mid-incident shape,
# e.g. a wrapper that falls back to production when its model errors).
_ZERO_SHARE_CRITICAL = 0.99

# search_path-proof (panel nit): the probe may run under an unusual role.
_TABLE_PRESENT_SQL = "SELECT to_regclass('public.alpha_event_ledger') IS NOT NULL AS table_present"

_IDENTITIES_SQL = """
    SELECT domain, model_id, model_version, count(*) AS n_rows
    FROM alpha_event_ledger
    WHERE predicted_at >= %s
      AND NOT is_backtest
      AND predicted_prob IS NOT NULL
    GROUP BY domain, model_id, model_version
    ORDER BY domain, n_rows DESC, model_id, model_version
"""

# Panel rework (all 7 legs): the base side is bounded FIRST (CTE + LIMIT), the
# join is an index-friendly ±60s range on (contract_id, predicted_at) — never a
# function-mangled equality Postgres cannot index — and the cutoff arrives as a
# concrete timestamptz computed in Python (a `now() - make_interval(...)`
# under a generic plan can defeat Timescale chunk pruning).
_PAIRS_SQL = """
    WITH base AS (
        SELECT contract_id, predicted_at, predicted_prob
        FROM alpha_event_ledger
        WHERE domain = %s AND model_id = %s AND model_version = %s
          AND predicted_at >= %s AND NOT is_backtest
          AND predicted_prob IS NOT NULL
        ORDER BY predicted_at DESC
        LIMIT %s
    )
    SELECT base.contract_id,
           base.predicted_at AS tick_at,
           base.predicted_prob AS p_a,
           b.predicted_prob AS p_b
    FROM base
    JOIN alpha_event_ledger b
      ON b.contract_id = base.contract_id
     AND b.predicted_at BETWEEN base.predicted_at - interval '60 seconds'
                            AND base.predicted_at + interval '60 seconds'
    WHERE b.domain = %s AND b.model_id = %s AND b.model_version = %s
      AND b.predicted_at >= %s AND NOT b.is_backtest
      AND b.predicted_prob IS NOT NULL
"""


def _resolve_db(db: Any | None) -> Any:
    """Injected handle or the shared singleton, resolved lazily (see LedgerProbe)."""
    if db is not None:
        return db
    try:
        from sibyl.db import get_db
    except Exception as exc:  # noqa: BLE001 - any import failure means "not here"
        raise SkipProbe(f"sibyl.db is unavailable ({type(exc).__name__}: {exc})") from exc
    try:
        return get_db()
    except Exception as exc:  # noqa: BLE001 - unconfigured is a location, not a fault
        raise SkipProbe(f"no database configured ({type(exc).__name__}: {exc})") from exc


def _fetch(db: Any, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    """Fetch dict rows under a statement timeout when the handle supports it.

    ``SET LOCAL`` inside the transaction scopes the timeout to this query only
    (the pool is shared — a bare SET would leak onto the next borrower). Test
    fakes without ``transaction()`` take the plain path.
    """
    if hasattr(db, "transaction"):
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute(f"SET LOCAL statement_timeout = {int(_QUERY_TIMEOUT_MS)}")
            # The plan must not hang on table statistics. With alpha_event_ledger's
            # histogram stale (it ended 08-26 after the ~09-12 stats reset), the
            # planner chose a rows=1 nested loop for the NFL pairs query and hit the
            # timeout on 6 of 6 daily digests (10-05..10-10). The hash join it falls
            # back to ran in 105-108 ms on the same data (2026-10-10 triage).
            cur.execute("SET LOCAL enable_nestloop = off")
            cur.execute(sql, params)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
    rows: list[dict[str, Any]] = db.fetch_all_dicts(sql, params)
    return rows


def _pair_stats(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Dedupe to one pair per (contract, tick), then the |Δp| distribution.

    The ±60s window can fan one base tick out to several b-rows (panel F7);
    keeping the first per (contract_id, tick_at) makes ``n_pairs`` mean paired
    TICKS. Non-finite probabilities are rejected so NaN cannot launder into OK.
    """
    seen: set[tuple[Any, Any]] = set()
    deltas: list[float] = []
    ticks: list[Any] = []
    for r in rows:
        key = (r.get("contract_id"), r.get("tick_at"))
        if key in seen:
            continue
        seen.add(key)
        try:
            p_a, p_b = float(r["p_a"]), float(r["p_b"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(p_a) and math.isfinite(p_b)):
            continue
        deltas.append(abs(p_a - p_b))
        ticks.append(r.get("tick_at"))
    if not deltas:
        return None
    deltas_sorted = sorted(deltas)

    def _pct(q: float) -> float:
        return deltas_sorted[min(len(deltas_sorted) - 1, int(q * len(deltas_sorted)))]

    span_h = None
    real_ticks = [t for t in ticks if t is not None]
    if len(real_ticks) >= 2:
        try:
            span_h = abs((max(real_ticks) - min(real_ticks)).total_seconds()) / 3600.0
        except (TypeError, AttributeError):
            span_h = None
    return {
        "n_pairs": len(deltas),
        "max_abs_delta_prob": max(deltas),
        "p50_abs_delta_prob": _pct(0.50),
        "p90_abs_delta_prob": _pct(0.90),
        "p99_abs_delta_prob": _pct(0.99),
        "zero_delta_share": round(sum(1 for d in deltas if d == 0.0) / len(deltas), 4),
        "pairs_span_hours": round(span_h, 1) if span_h is not None else None,
    }


class ParityProbe:
    """Do this domain's recorded identities actually FORECAST differently?

    ``db`` is injectable for tests; resolved lazily inside :meth:`run`.
    ``now`` is injectable so the window cutoff is deterministic under test.
    """

    name = "parity"
    summary = "shadow-vs-production forecast parity per domain (the #35 vacuous-pair class)"

    def __init__(self, db: Any | None = None, now: datetime | None = None) -> None:
        self._db = db
        self._now = now

    def run(self) -> list[Finding]:
        db = _resolve_db(self._db)
        try:
            present = db.fetch_all_dicts(_TABLE_PRESENT_SQL, ())
        except Exception as exc:  # noqa: BLE001 - unreachable DB is a location
            raise SkipProbe(f"database unreachable ({type(exc).__name__}: {exc})") from exc
        if not present or not present[0].get("table_present"):
            raise SkipProbe("alpha_event_ledger does not exist in this database")

        cutoff = (self._now or datetime.now(UTC)) - timedelta(days=_WINDOW_DAYS)
        identity_rows = db.fetch_all_dicts(_IDENTITIES_SQL, (cutoff,))
        by_domain: dict[str, list[dict[str, Any]]] = {}
        for row in identity_rows:
            by_domain.setdefault(str(row["domain"]), []).append(row)

        if not by_domain:
            return [
                Finding(
                    probe=self.name,
                    severity=Severity.NOTE,
                    headline=f"no ledger predictions in the last {_WINDOW_DAYS}d — nothing to pair",
                    measured={"rows_examined": 0, "window_days": _WINDOW_DAYS},
                )
            ]

        findings: list[Finding] = []
        for domain in sorted(by_domain):
            findings.append(self._domain_finding(db, domain, by_domain[domain], cutoff))
        return findings

    # ── per-domain ─────────────────────────────────────────────────────

    def _domain_finding(
        self, db: Any, domain: str, identities: list[dict[str, Any]], cutoff: datetime
    ) -> Finding:
        if len(identities) < 2:
            only = identities[0]
            return Finding(
                probe=self.name,
                severity=Severity.NOTE,
                headline=f"{domain}: single recorded identity — no shadow to compare",
                measured={
                    "n_identities": 1,
                    "model_id": str(only["model_id"]),
                    "model_version": int(only["model_version"]),
                    "n_rows_7d": int(only["n_rows"]),
                },
                inferred="parity is untestable here until a second identity records",
            )

        # ALL pairs among the top-k by volume (panel: top-two-by-volume drops
        # the shadow the week a promotion doubles production identities). The
        # domain's verdict is its WORST pair — the most-alike pair is the
        # suspect one.
        top = identities[:_MAX_IDENTITIES]
        pair_results: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]] = []
        for i in range(len(top)):
            for j in range(i + 1, len(top)):
                a, b = top[i], top[j]
                try:
                    rows = _fetch(
                        db,
                        _PAIRS_SQL,
                        (
                            domain,
                            str(a["model_id"]),
                            int(a["model_version"]),
                            cutoff,
                            _MAX_BASE_ROWS,
                            domain,
                            str(b["model_id"]),
                            int(b["model_version"]),
                            cutoff,
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 — timeout/failure = broken instrument
                    return Finding(
                        probe=self.name,
                        severity=Severity.ERROR,
                        headline=f"{domain}: pairs query failed — parity unmeasurable",
                        measured={
                            "query_timeout_ms": _QUERY_TIMEOUT_MS,
                            "n_identities": len(identities),
                            "error": f"{type(exc).__name__}: {exc}"[:200],
                        },
                        inferred=(
                            "the instrument broke, not the system — parity in this domain "
                            "is UNKNOWN, which cannot rule the #35 class out"
                        ),
                    )
                pair_results.append((a, b, _pair_stats(rows)))

        scored = [(a, b, s) for a, b, s in pair_results if s and s["n_pairs"] >= _MIN_PAIRS]
        if not scored:
            best_n = max((s["n_pairs"] for _a, _b, s in pair_results if s), default=0)
            return Finding(
                probe=self.name,
                severity=Severity.NOTE,
                headline=(
                    f"{domain}: no identity pair reaches {_MIN_PAIRS} same-tick pairs "
                    f"(best {best_n}) — underpowered"
                ),
                measured={
                    "n_pairs_best": best_n,
                    "n_identities": len(identities),
                    "n_pairs_evaluated": len(pair_results),
                },
                inferred="too few paired ticks to judge parity; not evidence either way",
            )

        def _vacuity_rank(item: tuple[dict[str, Any], dict[str, Any], dict[str, Any]]) -> tuple:
            _a, _b, s = item
            return (s["p99_abs_delta_prob"], -s["zero_delta_share"])

        a, b, stats = min(scored, key=_vacuity_rank)
        measured = {
            **stats,
            "n_identities": len(identities),
            "n_pairs_evaluated": len(pair_results),
            # Ranks, not roles (panel): which is production is an INFERENCE the
            # probe cannot make — volume rank is the measurement.
            "identity_rank_a": f"{a['model_id']} v{a['model_version']}",
            "identity_rank_b": f"{b['model_id']} v{b['model_version']}",
            "identical_eps": _IDENTICAL_EPS,
            "near_eps": _NEAR_EPS,
            "window_days": _WINDOW_DAYS,
        }
        all_pairs_max = {
            f"{x['model_id']} v{x['model_version']} vs {y['model_id']} v{y['model_version']}": s[
                "max_abs_delta_prob"
            ]
            for x, y, s in scored
        }
        measured["all_pairs_max_abs_delta"] = all_pairs_max

        vacuous = (
            stats["p99_abs_delta_prob"] < _IDENTICAL_EPS
            or stats["zero_delta_share"] >= _ZERO_SHARE_CRITICAL
        )
        span = stats.get("pairs_span_hours")
        span_ok = isinstance(span, (int, float)) and span >= _MIN_CRITICAL_SPAN_H
        if vacuous and span_ok:
            return Finding(
                probe=self.name,
                severity=Severity.CRITICAL,
                headline=(
                    f"{domain}: two identities emit numerically identical forecasts "
                    f"({measured['identity_rank_a']} vs {measured['identity_rank_b']})"
                ),
                measured=measured,
                inferred=(
                    "the #35 class — candidate explanations, in observed order of "
                    "likelihood: the forecast path has no model dependence (crypto's "
                    "was a pure lognormal behind an off flag), the second identity "
                    "re-serves the first's output, or the two versions are genuinely "
                    "equivalent. Whichever holds, every paired comparison between "
                    "them is vacuous; the gate comparator refuses rather than passes"
                ),
                remedy=(
                    "find what actually produces the forecast (crypto: "
                    "SIBYL_CRYPTO_V18_DENSITY); a challenger cannot mean anything "
                    "until the model is re-coupled"
                ),
            )
        if vacuous:
            return Finding(
                probe=self.name,
                severity=Severity.WARN,
                headline=(
                    f"{domain}: forecasts numerically identical over a short span "
                    f"({span if span is not None else '?'}h < {_MIN_CRITICAL_SPAN_H:g}h)"
                ),
                measured=measured,
                inferred=(
                    "identical but not yet persistent — could be a deploy-window "
                    "clamp/fallback flap rather than the #35 standing condition; "
                    "re-run once the window spans more hours"
                ),
            )
        if stats["p90_abs_delta_prob"] < _NEAR_EPS:
            return Finding(
                probe=self.name,
                severity=Severity.WARN,
                headline=(
                    f"{domain}: forecasts nearly identical "
                    f"(p90 |Δp| = {stats['p90_abs_delta_prob']:.2e})"
                ),
                measured=measured,
                inferred=(
                    "most paired ticks sit inside the gate guard's refusal floor — "
                    "either a vestigial residual (the #35 shape), partial re-serving, "
                    "or two models that have converged; the paired gate will refuse"
                ),
                remedy="verify the second identity is a genuinely different model",
            )
        return Finding(
            probe=self.name,
            severity=Severity.OK,
            headline=(
                f"{domain}: most-alike identity pair still differs "
                f"(p90 |Δp| = {stats['p90_abs_delta_prob']:.2e})"
            ),
            measured=measured,
            inferred="no pair among the top identities is numerically vacuous",
        )
