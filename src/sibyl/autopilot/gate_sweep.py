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

# NO COALESCE on version. A NULL version and a genuine version 0 are different
# facts, and in THIS repo version 0 is a real identity — mlb and nhl are both
# registered at version 0 (the ADR-025 §4 honest rebaselines), and their ledger
# rows key on it. Collapsing NULL into 0 would silently sweep an unversioned row
# as if it were those models (panel review of #1756, 3 legs).
_ARMED_SQL = (
    "SELECT domain, model_id, version "
    "FROM model_registry WHERE status = %s ORDER BY domain, model_id"
)

#: Verdict strings that constitute a real pass. An allowlist, never a truthy
#: field: a schema drift that returns the STRING "false" would make
#: ``bool(...)`` True and fail the gate OPEN.
_PASSING_VERDICTS = frozenset({"pass_superiority", "pass_non_inferiority"})


@dataclass(frozen=True)
class GateResult:
    """One challenger's verdict, or the error that prevented one.

    ``verdict`` is None only when the gate raised — an infrastructure failure,
    reported rather than silently swallowed. A gate that cannot run is NOT a
    passing gate (mirrors the ReviewStatus discipline in
    ``dispatch/pr_review``: "the checker died" must never read as "the checker
    approved").

    ``pre_registered`` and ``n_matched`` are ``None`` when the gate raised —
    NOT ``False``/``0``. Fabricating a definite value for something never
    measured is the same class of dishonesty the whole kernel exists to avoid.
    """

    domain: str
    challenger_id: str
    challenger_version: int | None
    verdict: str | None
    passed: bool
    pre_registered: bool | None
    n_matched: int | None
    reason: str
    error: str | None = None

    @property
    def actionable(self) -> bool:
        """True only for a real, pre-registered, canonically-named PASS.

        Every conjunct closes a distinct failure: ``error is None`` (a dead
        gate is not an approval), ``pre_registered`` (an unregistered trial is
        unconfirmable by design — if the gate ever returned ``passed=True``
        without one, this would report an actionable pass on the exact
        condition the anti-hypothesis-shopping rule exists to prevent), and the
        verdict allowlist (a truthy non-boolean cannot fail this open).
        """
        return (
            self.error is None
            and bool(self.pre_registered)
            and self.passed is True
            and self.verdict in _PASSING_VERDICTS
        )

    @property
    def decisive(self) -> bool:
        """Did the gate reach a DECISION (pass or fail), as opposed to
        declining to decide?

        INSUFFICIENT is not a rejection — it means "not yet evaluated". The
        pre-registration's acceptance rate must count only decisive verdicts;
        carrying insufficiencies into the denominator drives the rate toward
        zero and confounds the very trend being measured.
        """
        if self.error is not None or not self.pre_registered:
            return False
        v = self.verdict or ""
        return v in _PASSING_VERDICTS or v.startswith("fail")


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
        raw_version = row.get("version")
        version = None if raw_version is None else int(raw_version)
        try:
            verdict = live_confirmation(
                db,
                domain=domain,
                challenger_id=challenger_id,
                challenger_version=version if version is not None else 0,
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
                    # UNKNOWN, not False/0 — the gate never got far enough to
                    # measure these, and a fabricated definite value is exactly
                    # the dishonesty this kernel exists to prevent.
                    pre_registered=None,
                    n_matched=None,
                    reason="gate raised",
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        raw_verdict = verdict.get("verdict")
        raw_reason = verdict.get("reason")
        raw_n = verdict.get("n_matched")
        results.append(
            GateResult(
                domain=domain,
                challenger_id=challenger_id,
                challenger_version=version,
                # Never str() a None into the string "None" — a missing verdict
                # is missing, not a verdict literally named None.
                verdict=None if raw_verdict is None else str(raw_verdict),
                passed=verdict.get("passed") is True,
                pre_registered=(
                    None
                    if verdict.get("pre_registered") is None
                    else bool(verdict.get("pre_registered"))
                ),
                n_matched=None if raw_n is None else int(raw_n),
                reason="" if raw_reason is None else str(raw_reason),
            )
        )
    return results


def summarize(results: list[GateResult]) -> dict[str, Any]:
    """Aggregate a sweep into a TRUE PARTITION of outcomes.

    Every result lands in exactly one bucket, checked by an assertion. The
    previous version was not a partition and misreported in two ways (panel
    review of #1756):

    * A registered challenger with an INSUFFICIENT verdict (``n < min_n``)
      satisfied "registered and not passed" and was counted as **rejected** —
      claiming the gate rejected a challenger when it had declined to decide.
    * A hypothetical ``passed=True`` with no pre-registration counted in BOTH
      ``n_passed`` and ``unregistered``. Unreachable today; the summary is
      exactly where you would want to detect it becoming reachable.

    ``ineligible`` (was ``unregistered``) is NOT a neutral category: something
    reached ``shadow_production`` without a frozen pre-registration, which is a
    process breach and should page an operator, not read as a healthy zero.

    NOTE FOR THE RSI EXPERIMENT: do NOT derive the acceptance statistic from
    this function. Its denominator is armed registry rows; the experiment's
    denominator is assigned proposal slots, and proposals that never reach the
    registry are invisible here.
    """
    buckets = {"errors": 0, "ineligible": 0, "passed": 0, "rejected": 0, "insufficient": 0}
    for r in results:
        # Precedence is deliberate and mutually exclusive, worst-first.
        if r.error is not None:
            buckets["errors"] += 1
        elif not r.pre_registered:
            buckets["ineligible"] += 1
        elif r.actionable:
            buckets["passed"] += 1
        elif r.decisive:
            buckets["rejected"] += 1
        else:
            buckets["insufficient"] += 1

    total = sum(buckets.values())
    assert total == len(results), (
        f"summarize buckets are not a partition: {total} != {len(results)}"
    )

    return {
        "n_armed": len(results),
        "n_passed": buckets["passed"],
        "n_rejected": buckets["rejected"],
        "n_insufficient": buckets["insufficient"],
        "ineligible": buckets["ineligible"],
        "errors": buckets["errors"],
        # Decisive verdicts only — the honest denominator for any per-sweep
        # acceptance rate. Insufficiencies are "not yet evaluated".
        "n_decisive": buckets["passed"] + buckets["rejected"],
        "complete": buckets["errors"] == 0,
        "results": [asdict(r) for r in results],
    }


def archive_sweep(db: Any, results: list[GateResult], *, _record: Any = None) -> int:
    """Archive each live-gate verdict to ``research_verdicts``. Returns rows written.

    ``sweep()`` stays read-only BY CONSTRUCTION — this is a deliberately
    SEPARATE function so that property is preserved and still asserted by
    ``test_gate_sweep.py``. Until this existed, the sweep's verdicts survived
    only as comments in this module's own source, which is why a module written
    because "rejections are evidence" had zero production callers.

    Outcome mapping is deliberately asymmetric, mirroring ``GateResult`` and the
    ``ReviewStatus`` discipline it cites: a raised gate or an unregistered trial
    records ``INSUFFICIENT``, never ``FAIL``. "The checker died" and "the trial
    was never registered" must never be archived as "the challenger lost" — that
    would turn an infrastructure gap into permanent evidence against an idea.

    Fail-soft per row: one bad write never abandons the rest of the sweep.

    **NOT YET WIRED.** This has no production caller, because ``sweep()`` does
    not either — that is the pre-existing "unattended gate" condition the module
    README describes, and adding an invocation path (a CLI entry point plus a
    timer) is a separate change with its own operator surface. Stated here rather
    than implied away: an archive nobody invokes records nothing, and "the table
    is empty" must never be read as "nothing was rejected".
    """
    if _record is None:
        from sibyl.research.verdicts import record_verdict as _record  # noqa: N806

    written = 0
    for result in results:
        verdict = result.verdict
        if result.error is not None or verdict is None:
            outcome, reason_code = "INSUFFICIENT", "gate_raised"
        elif str(verdict).startswith("insufficient") or not result.pre_registered:
            outcome, reason_code = "INSUFFICIENT", str(verdict)
        elif result.actionable:
            outcome, reason_code = "PASS", str(verdict)
        else:
            outcome, reason_code = "FAIL", str(verdict)

        try:
            _record(
                db,
                subject_kind="model",
                subject_id=result.challenger_id,
                subject_version=result.challenger_version,
                domain=result.domain,
                definition={"challenger_id": result.challenger_id},
                outcome=outcome,
                stage="live_gate",
                reason_code=reason_code,
                reason_detail={
                    "reason": result.reason,
                    "error": result.error,
                    "n_matched": result.n_matched,
                    "pre_registered": result.pre_registered,
                    "passed": result.passed,
                },
                n_observations=result.n_matched,
                idempotency_key="|".join(
                    [
                        "live_gate",
                        result.domain,
                        result.challenger_id,
                        str(result.challenger_version),
                        reason_code,
                    ]
                ),
                source="gate_sweep",
                written_by="auto:gate_sweep",
                write_trigger="gate_sweep.py:archive_sweep",
            )
            written += 1
        except Exception:  # noqa: BLE001 — an archive miss never abandons a sweep
            logger.debug(
                "verdict archive: gate-sweep row failed for %s/%s",
                result.domain,
                result.challenger_id,
                exc_info=True,
            )
    return written
