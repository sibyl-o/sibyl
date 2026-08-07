"""Sweep every armed shadow challenger through the ADR-021 Layer-1 live gate.

Why this module exists
----------------------
Until 2026-08-07 the promotion gate had **never rendered a verdict** in the
system's life: ``promotion_trial_registry`` held one pre-registration from
2026-07-05 and nothing ever evaluated it. The gate itself was fine — the
evaluator, the graduated INSUFFICIENT → NON-INFERIORITY → SUPERIORITY ladder,
and the frozen per-trial thresholds all worked the moment they were invoked by
hand. What was missing was a *caller*: the only code path that computes a live
verdict lives inside ``retrain_loop``, and crypto is not scheduled into it.

So the flywheel's actuation stage was not broken. It was **unattended**.

This module is the attendant. It is deliberately the smallest possible thing:
enumerate armed challengers, ask the existing gate about each, record what it
said. It computes no statistics of its own and owns no thresholds — every bar
comes from the challenger's frozen pre-registration, exactly as
``live_confirmation`` reads it.

Read-only by construction
-------------------------
:func:`sweep` NEVER promotes, demotes, writes a registry row, or mutates a
trial. It answers a question nobody had asked the system — "what does the gate
say about each armed challenger right now?" — and returns the answers. The
decision to act on a verdict is a separate, operator-gated step, and under the
v1.1 pre-registration (``docs/preregistration/2026-08-07-rsi-kernel-v1.1.md``
§7) no production pointer may flip before 2026-08-19 regardless of verdict.

First real output (2026-08-07), preserved because rejections are evidence::

    crypto   crypto_20260704_1900   fail_superiority   n=1050
             delta=-0.000896  CI=[-0.002075,-0.000173]  (challenger WORSE)
    equities equities_v8_use_meta…  insufficient_no_pre_registration  n=0
    hedging  deep_hedger_{btc,eth,spy}  insufficient_no_pre_registration  n=0

Four of five armed shadows are permanently unconfirmable because nothing ever
pre-registered them — an unregistered trial cannot be confirmed, by design
(anti-hypothesis-shopping). That is the real throughput constraint, and it is
*enrolment*, not actuation.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any

from sibyl.autopilot.live_confirmation import live_confirmation

logger = logging.getLogger(__name__)

# Armed challengers are exactly the registry's shadow tier. A model in any
# other status is not claiming to be promotable and is not swept.
_ARMED_STATUS = "shadow_production"

_ARMED_SQL = (
    "SELECT domain, model_id, COALESCE(version, 0) AS version "
    "FROM model_registry WHERE status = %s ORDER BY domain, model_id"
)


@dataclass(frozen=True)
class GateResult:
    """One challenger's verdict, or the error that prevented one.

    ``verdict`` is None only when the gate raised — an infrastructure failure,
    which is reported rather than silently swallowed. A gate that cannot run is
    NOT a passing gate, and callers must treat ``verdict is None`` as
    non-passing (mirrors the ReviewStatus discipline in ``dispatch/pr_review``:
    "the checker died" must never read as "the checker approved").
    """

    domain: str
    challenger_id: str
    challenger_version: int
    verdict: str | None
    passed: bool
    pre_registered: bool
    n_matched: int
    reason: str
    error: str | None = None

    @property
    def actionable(self) -> bool:
        """True only for a real PASS. Errors and INSUFFICIENT are not passes."""
        return self.error is None and self.passed


def sweep(db: Any, *, domains: tuple[str, ...] | None = None) -> list[GateResult]:
    """Evaluate every armed shadow challenger. Never mutates anything.

    ``domains`` optionally restricts the sweep; None sweeps all. One
    challenger's failure never aborts the sweep — a gate that dies on row 2
    must still report rows 3..N, or a single bad challenger hides every other
    verdict.
    """
    rows = db.fetch_all_dicts(_ARMED_SQL, (_ARMED_STATUS,)) or []
    results: list[GateResult] = []
    for row in rows:
        domain = str(row["domain"])
        if domains and domain not in domains:
            continue
        challenger_id = str(row["model_id"])
        version = int(row["version"] or 0)
        try:
            verdict = live_confirmation(
                db,
                domain=domain,
                challenger_id=challenger_id,
                challenger_version=version,
            ).to_dict()
        except Exception as exc:  # noqa: BLE001 — one bad row must not blind the rest
            logger.warning("gate_sweep: %s/%s raised", domain, challenger_id, exc_info=True)
            results.append(
                GateResult(
                    domain=domain,
                    challenger_id=challenger_id,
                    challenger_version=version,
                    verdict=None,
                    passed=False,
                    pre_registered=False,
                    n_matched=0,
                    reason="gate raised",
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        results.append(
            GateResult(
                domain=domain,
                challenger_id=challenger_id,
                challenger_version=version,
                verdict=str(verdict.get("verdict")),
                passed=bool(verdict.get("passed")),
                pre_registered=bool(verdict.get("pre_registered")),
                n_matched=int(verdict.get("n_matched") or 0),
                reason=str(verdict.get("reason") or ""),
            )
        )
    return results


def summarize(results: list[GateResult]) -> dict[str, Any]:
    """Aggregate a sweep for logging/digest use.

    ``unregistered`` is surfaced as a first-class count because it is the
    throughput constraint: a challenger nobody pre-registered can never be
    confirmed, no matter how good it is.
    """
    return {
        "n_armed": len(results),
        "n_passed": sum(1 for r in results if r.actionable),
        "n_rejected": sum(
            1 for r in results if r.error is None and r.pre_registered and not r.passed
        ),
        "unregistered": sum(1 for r in results if r.error is None and not r.pre_registered),
        "errors": sum(1 for r in results if r.error is not None),
        "results": [asdict(r) for r in results],
    }
