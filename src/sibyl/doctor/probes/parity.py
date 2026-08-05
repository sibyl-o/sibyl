"""Shadow-vs-production forecast parity — hunting the #35 class in every domain.

THE INCIDENT THIS ENCODES (#35, settled 2026-08-05): crypto's bracket ladder was
a pure ``lognormal_p_above(spot, vol, tte)`` with zero learned parameters while
the v18 density flag was off, so production and its shadow emitted numerically
identical forecasts for weeks — and the paired promotion gate auto-passed a
Δ≡0 non-inferiority the whole time. Every check keyed on LABELS (the
``(model_id, model_version)`` tuple), which differed; nothing asked whether the
NUMBERS differed. The gate comparators now refuse numerically identical sets
(``scoreboard_pairs.NUMERICAL_IDENTITY_REASON``); this probe is the detection
half — it sweeps ALL domains that record two identities and reports whether the
forecasts genuinely differ, so "sports/equities are model-driven" is a
measurement, not a belief.

Report-not-gate: the probe never blocks anything. It pairs the two
most-recorded identities per domain on ``(contract_id, minute(predicted_at))``
— the same-tick join the shadow forecaster's design guarantees — and measures
the |Δ predicted_prob| distribution in FORECAST space (unlike the gate guard,
which deliberately works in the gate's own loss space; see the SEMANTICS note
on ``NUMERICAL_IDENTITY_REASON``).
"""

from __future__ import annotations

from typing import Any

from sibyl.doctor.probe import Finding, Severity, SkipProbe

_WINDOW_DAYS = 7
_MAX_PAIRS_PER_DOMAIN = 5000
_MIN_PAIRS = 100
# Below this, two identities are indistinguishable in forecast space — the #35
# signature. Its observed residual reached 1.5e-6 (a per-artifact vol fallback),
# so the cutoff sits ABOVE that (else the live incident itself would have
# rendered WARN, not CRITICAL — the first draft of this constant made exactly
# that mistake and the residual regression test caught it).
_IDENTICAL_EPS = 1e-5
# Below this, suspiciously close — the gate guard's own floor; drift toward
# auto-pass territory should be visible here first.
_NEAR_EPS = 1e-4

# Same form as LedgerProbe's check, so the two probes' skip behavior matches.
_TABLE_PRESENT_SQL = "SELECT to_regclass(%s) IS NOT NULL AS table_present"

_IDENTITIES_SQL = """
    SELECT domain, model_id, model_version, count(*) AS n_rows
    FROM alpha_event_ledger
    WHERE predicted_at >= now() - make_interval(days => %s)
      AND NOT is_backtest
    GROUP BY domain, model_id, model_version
    ORDER BY domain, n_rows DESC
"""

# Same-tick pairing: the shadow forecaster scores production's own tick, so the
# minute bucket is a faithful join key; ORDER BY newest keeps the sample current
# when the LIMIT bites.
_PAIRS_SQL = """
    SELECT a.predicted_prob AS p_prod, b.predicted_prob AS p_shadow
    FROM alpha_event_ledger a
    JOIN alpha_event_ledger b
      ON a.contract_id = b.contract_id
     AND date_trunc('minute', a.predicted_at) = date_trunc('minute', b.predicted_at)
    WHERE a.domain = %s AND b.domain = %s
      AND a.model_id = %s AND a.model_version = %s
      AND b.model_id = %s AND b.model_version = %s
      AND a.predicted_at >= now() - make_interval(days => %s)
      AND b.predicted_at >= now() - make_interval(days => %s)
      AND NOT a.is_backtest AND NOT b.is_backtest
      AND a.predicted_prob IS NOT NULL AND b.predicted_prob IS NOT NULL
    ORDER BY a.predicted_at DESC
    LIMIT %s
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


class ParityProbe:
    """Do this domain's two recorded identities actually FORECAST differently?

    ``db`` is injectable for tests; resolved lazily inside :meth:`run`.
    """

    name = "parity"
    summary = "shadow-vs-production forecast parity per domain (the #35 vacuous-pair class)"

    def __init__(self, db: Any | None = None) -> None:
        self._db = db

    def run(self) -> list[Finding]:
        db = _resolve_db(self._db)
        try:
            present = db.fetch_all_dicts(_TABLE_PRESENT_SQL, ("alpha_event_ledger",))
        except Exception as exc:  # noqa: BLE001 - unreachable DB is a location
            raise SkipProbe(f"database unreachable ({type(exc).__name__}: {exc})") from exc
        if not present or not present[0].get("table_present"):
            raise SkipProbe("alpha_event_ledger does not exist in this database")

        identity_rows = db.fetch_all_dicts(_IDENTITIES_SQL, (_WINDOW_DAYS,))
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
            findings.append(self._domain_finding(db, domain, by_domain[domain]))
        return findings

    def _domain_finding(self, db: Any, domain: str, identities: list[dict[str, Any]]) -> Finding:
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
                inferred="parity is untestable here until a shadow identity records",
            )

        # Top two by recorded volume = production + its shadow, by construction
        # of the shadow-forecaster design (both record every scored tick).
        prod, shadow = identities[0], identities[1]
        pairs = db.fetch_all_dicts(
            _PAIRS_SQL,
            (
                domain,
                domain,
                str(prod["model_id"]),
                int(prod["model_version"]),
                str(shadow["model_id"]),
                int(shadow["model_version"]),
                _WINDOW_DAYS,
                _WINDOW_DAYS,
                _MAX_PAIRS_PER_DOMAIN,
            ),
        )
        deltas = [
            abs(float(r["p_prod"]) - float(r["p_shadow"]))
            for r in pairs
            if r.get("p_prod") is not None and r.get("p_shadow") is not None
        ]
        ids = {
            "production_identity": f"{prod['model_id']} v{prod['model_version']}",
            "shadow_identity": f"{shadow['model_id']} v{shadow['model_version']}",
        }
        if len(deltas) < _MIN_PAIRS:
            return Finding(
                probe=self.name,
                severity=Severity.NOTE,
                headline=f"{domain}: {len(deltas)} same-tick pairs (< {_MIN_PAIRS}) — underpowered",
                measured={"n_pairs": len(deltas), "n_identities": len(identities), **ids},
                inferred="too few paired ticks to judge parity; not evidence either way",
            )

        max_abs = max(deltas)
        zero_share = sum(1 for d in deltas if d == 0.0) / len(deltas)
        measured = {
            "n_pairs": len(deltas),
            "max_abs_delta_prob": max_abs,
            "zero_delta_share": round(zero_share, 4),
            "n_identities": len(identities),
            **ids,
        }
        if max_abs < _IDENTICAL_EPS:
            return Finding(
                probe=self.name,
                severity=Severity.CRITICAL,
                headline=f"{domain}: shadow and production forecasts are numerically identical",
                measured=measured,
                inferred=(
                    "the #35 class: the learned model does not influence this domain's "
                    "recorded forecast (or the shadow re-serves production's output). Every "
                    "paired comparison here is vacuous; the gate comparator will refuse it "
                    "as numerically_identical rather than auto-pass"
                ),
                remedy=(
                    "find what actually produces the forecast (crypto's was a pure lognormal "
                    "behind an off flag — SIBYL_CRYPTO_V18_DENSITY); a challenger cannot mean "
                    "anything until the model is re-coupled"
                ),
            )
        if max_abs < _NEAR_EPS:
            return Finding(
                probe=self.name,
                severity=Severity.WARN,
                headline=f"{domain}: forecasts nearly identical (max |Δp| = {max_abs:.2e})",
                measured=measured,
                inferred=(
                    "within the gate guard's refusal floor — either a vestigial residual "
                    "(the #35 shape) or two models that have converged; the paired gate "
                    "will refuse either way"
                ),
                remedy="verify the shadow is a genuinely different model, not a re-serve",
            )
        return Finding(
            probe=self.name,
            severity=Severity.OK,
            headline=f"{domain}: identities genuinely differ (max |Δp| = {max_abs:.2e})",
            measured=measured,
        )
