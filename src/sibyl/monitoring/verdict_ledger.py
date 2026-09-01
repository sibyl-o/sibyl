"""B-7 — the RSI verdict collector's extraction layer.

**Why this is load-bearing rather than convenient.**
``SuccessExitStatus=42`` flips ``Result`` to ``success`` but *preserves*
``ExecMainStatus=42`` (re-measured on gmk, systemd 257.13). An earlier claim
here — that the blessed code collapsed to 0, making a detection byte-identical
to a clean run — was a measurement artifact: a ``Type=simple`` unit reports
``active`` the instant its process is *forked*, so polling ``ActiveState`` read
the unset ``0/0`` before the process had exited. Corrected with
``Type=oneshot``, a blessed detection reads ``success|42`` against a clean
run's ``success|0``.

So the pair ``(Result, ExecMainStatus)`` does encode all three states. What is
true is narrower: the verdict is carried but **unsurfaced** (every consumer is
failure-triggered — ``decision_support`` enumerates ``list-units --failed``,
which never lists a unit whose ``Result`` is ``success``; systemd offers
``OnFailure=`` and no ``OnSuccess=``), **unpersisted on the production launch
path** (plain ``systemd-run`` with no ``RemainAfterExit=yes`` loses the property
to unit GC — replayed on gmk, a transient reads ``0/0`` after it has really
exited), and **unelaborated** (this contract gives every detection the same 42,
so the integer is a detection bit and never the evidence).

The artifact is therefore the durable, payload-bearing channel — which makes
this module the channel a research *verdict*, as opposed to a detection bit,
can travel on.

**The incident it is null-tested against.** A canary ``HALT`` sat unread for
three days and a ``TERMINAL`` derivation for two, while each artifact existed on
disk the whole time. The accompanying tests replay both verbatim and assert this
module would have surfaced them — a gate is tested against the thing that
motivated it, not against fixtures written to make it pass.

**Per-artifact adapters, not one permissive parser.** The four verdict shapes
disagree: ``canary_*_verdict.json`` uses ``passed``/``reason``, ``outcome.json``
uses ``outcome``/``detail``, ``derivation_report.json`` uses
``terminal_finding``/``viable``, ``sweep_artifact.json`` uses
``verdict``/``launch_blocked_by``. An "extract whatever is present" reader would
silently return a fieldless record for a shape it did not understand, which is
the failure this module exists to prevent. An unrecognised shape is
:data:`UNPARSEABLE` — a row and an alarm, never silence.

**Absence is a row.** :data:`NO_ARTIFACT` exists because the worst silent path is
a unit that completes and writes nothing. "Emits nothing when nothing changed"
must never cover that case.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

#: A completed run produced nothing. The worst silent path — never a no-op.
NO_ARTIFACT = "NO_ARTIFACT"

#: The file exists but is not a shape we understand, or is malformed. An alarm,
#: because a verdict we cannot read is indistinguishable from one that never
#: came, and both are losses.
UNPARSEABLE = "UNPARSEABLE"

#: Outcomes that do NOT demand the operator. Everything else does — including
#: SEALED, because a sealed collection is precisely the event being waited on.
_ROUTINE_OUTCOMES = frozenset({"SATISFIABLE", "PASSED", "VIABLE", "GATES_GREEN"})


@dataclass(frozen=True)
class Verdict:
    """One extracted research verdict, ready to append to the ledger."""

    source: str
    run: str
    attempt: str
    kind: str
    outcome: str
    actionable: bool
    headline: str
    content_sha256: str
    provenance: dict[str, Any] = field(default_factory=dict)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _run_and_attempt(source: str) -> tuple[str, str]:
    """Derive ``(run, attempt)`` from a path under ``data/research/``.

    ``data/research/rsi_run4/attempt2/outcome.json`` -> ``("rsi_run4", "attempt2")``
    ``data/research/rsi_run3/canary_run3_verdict.json`` -> ``("rsi_run3", "-")``
    """
    parts = source.replace("\\", "/").split("/")
    try:
        i = parts.index("research")
    except ValueError:
        return ("-", "-")
    run = parts[i + 1] if len(parts) > i + 1 else "-"
    attempt = parts[i + 2] if len(parts) > i + 3 else "-"
    return (run, attempt)


def _canary(doc: dict[str, Any]) -> tuple[str, str]:
    if doc.get("refused"):
        return "REFUSED", f"canary REFUSED: {doc.get('reason', 'no reason recorded')}"
    if doc.get("passed") is True:
        return "PASSED", "canary passed"
    return "HALT", f"canary HALT — {doc.get('reason', 'no reason recorded')}"


def _outcome(doc: dict[str, Any]) -> tuple[str, str]:
    raw = str(doc.get("outcome", "")).upper() or UNPARSEABLE
    return raw, f"outcome={raw.lower()} {doc.get('detail', '')}".strip()


def _derivation(doc: dict[str, Any]) -> tuple[str, str]:
    finding = doc.get("terminal_finding")
    if finding:
        return "TERMINAL", f"derivation TERMINAL — {finding}"
    if doc.get("viable") is False:
        return "TERMINAL", "derivation reports viable=false with no terminal_finding"
    return "VIABLE", "derivation viable"


def _sweep(doc: dict[str, Any]) -> tuple[str, str]:
    blocked = doc.get("launch_blocked_by") or []
    verdict = str(doc.get("verdict", "")).upper() or UNPARSEABLE
    if blocked:
        return "BLOCKED", f"sweep {verdict.lower()} but launch_blocked_by={blocked}"
    return verdict, f"sweep verdict={verdict.lower()}, launch not blocked"


def _bundle(doc: dict[str, Any]) -> tuple[str, str]:
    """The pre-launch gate bundle: a top-level ``ok`` plus per-gate sub-results.

    It has no ``verdict`` field, which is why reusing the sweep adapter made it
    extract as UNPARSEABLE against the real gmk artifact.

    ``non_inert`` is surfaced deliberately. A6 was TERMINAL because a zero-pass
    null makes the pass-fraction endpoint structurally blind; ``non_inert``
    reports whether that defect is repaired, so it is the single most load-bearing
    field in the bundle and does not belong buried in sub-results.
    """
    gates = {k: v for k, v in doc.items() if isinstance(v, dict) and "ok" in v}
    failed = sorted(k for k, v in gates.items() if v.get("ok") is not True)
    raw_mc = doc.get("decision_null_mc")
    mc: dict[str, Any] = raw_mc if isinstance(raw_mc, dict) else {}
    non_inert = mc.get("non_inert")
    inert_note = "" if non_inert is None else f", non_inert={non_inert}"
    if doc.get("ok") is True and not failed:
        return "GATES_GREEN", f"prelaunch gates green ({len(gates)} checked){inert_note}"
    detail = ", ".join(failed) if failed else "top-level ok is not True"
    return "GATES_RED", f"prelaunch gates RED — failing: {detail}{inert_note}"


#: Filename fragment -> (kind, adapter). Order matters: first match wins.
_ADAPTERS: tuple[tuple[str, str, Any], ...] = (
    ("canary", "canary_verdict", _canary),
    ("derivation_report", "derivation_report", _derivation),
    ("sweep_artifact", "sweep_artifact", _sweep),
    ("prelaunch_bundle", "prelaunch_bundle", _bundle),
    ("outcome", "outcome", _outcome),
)


def extract_verdict(source: str, text: str) -> Verdict | None:
    """Parse one verdict artifact into a :class:`Verdict`.

    Returns ``None`` only when *source* is not a recognised verdict artifact at
    all. A recognised artifact that is malformed yields an
    :data:`UNPARSEABLE` verdict — never ``None``, never silence, because a
    verdict we cannot read is still a verdict we did not receive.
    """
    name = source.replace("\\", "/").rsplit("/", 1)[-1]
    for fragment, kind, adapter in _ADAPTERS:
        if fragment not in name:
            continue
        run, attempt = _run_and_attempt(source)
        digest = _sha256(text)
        try:
            doc = json.loads(text)
            if not isinstance(doc, dict):
                raise ValueError("verdict artifact is not a JSON object")
        except ValueError as exc:
            return Verdict(
                source=source,
                run=run,
                attempt=attempt,
                kind=kind,
                outcome=UNPARSEABLE,
                actionable=True,
                headline=f"{kind} could not be parsed: {exc}",
                content_sha256=digest,
            )
        outcome, headline = adapter(doc)
        raw_prov = doc.get("provenance")
        prov: dict[str, Any] = raw_prov if isinstance(raw_prov, dict) else {}
        prov_attempt = prov.get("attempt")
        if attempt == "-" and prov_attempt is not None:
            attempt = str(prov_attempt)
        return Verdict(
            source=source,
            run=run,
            attempt=attempt,
            kind=kind,
            outcome=outcome,
            actionable=outcome not in _ROUTINE_OUTCOMES,
            headline=headline,
            content_sha256=digest,
            provenance=prov,
        )
    return None


def classify_unknown(source: str) -> Verdict:
    """A verdict-shaped file in a watched location that no adapter recognises.

    Appendix A's meta-deny lesson applied to artifacts: a new file matches
    nothing at creation and is load-bearing after the change that starts writing
    it. Silently ignoring it is how a renamed artifact takes the verdict channel
    down without anyone noticing, so discovery fails CLOSED.
    """
    run, attempt = _run_and_attempt(source)
    name = source.replace("\\", "/").rsplit("/", 1)[-1]
    return Verdict(
        source=source,
        run=run,
        attempt=attempt,
        kind="unknown",
        outcome=UNPARSEABLE,
        actionable=True,
        headline=(
            f"unrecognised verdict artifact {name} — no adapter claims it, so its "
            "verdict is not being collected. Add an adapter or confirm it is not one."
        ),
        content_sha256="",
    )


def reconcile_run(*, run: str, attempt: str, verdicts: list[Verdict]) -> list[Verdict]:
    """Return *verdicts*, or a single :data:`NO_ARTIFACT` row if there are none.

    Called when a research unit COMPLETES. A finished run that wrote nothing is
    the worst silent path: nothing reads the blessed exit status (see the module
    docstring), so "no artifact" means the verdict is simply gone. It must occupy a row and
    page, exactly like a bad one.
    """
    if verdicts:
        return verdicts
    return [
        Verdict(
            source=f"data/research/{run}/{attempt}",
            run=run,
            attempt=attempt,
            kind="absent",
            outcome=NO_ARTIFACT,
            actionable=True,
            headline=(
                f"{run}/{attempt} completed and wrote NO verdict artifact. The exit "
                "status is never read, so it is unrecoverable — treat as a "
                "lost result, not a quiet run."
            ),
            content_sha256="",
        )
    ]


def _identity(v: Verdict) -> tuple[str, str, str]:
    """Semantic lineage of a verdict: which run, attempt and artifact kind."""
    return (v.run, v.attempt, v.kind)


@dataclass(frozen=True)
class IngestResult:
    """Outcome of offering one verdict to the ledger."""

    action: str  # "appended" | "duplicate" | "conflict"
    rows: list[Verdict]
    actionable: bool
    message: str = ""


def ingest(existing: list[Verdict], new: Verdict) -> IngestResult:
    """Append *new* to *existing*, distinguishing a re-scan from a mutation.

    Three cases, and the difference between the last two is the whole point:

    * **appended** — a lineage not seen before.
    * **duplicate** — same lineage, same ``content_sha256``. A no-op, which is
      what makes restart-rescan and a re-run of the collector safe.
    * **conflict** — same lineage, DIFFERENT bytes. Either a re-derivation
      mislabelled as the same attempt, or nondeterminism under identical
      provenance. Both are research-critical. The row is kept and the operator
      told; it is never an overwrite and never a drop.
    """
    ident = _identity(new)
    # Every row of this lineage, not just the first. A lineage can legitimately
    # hold several payloads (a revision is retained, never overwritten), so
    # "have I already recorded these bytes?" must be asked of ALL of them.
    # Returning on the first identity match made a revised lineage re-conflict
    # on every scan and re-append forever — measured on gmk as 40 rows carrying
    # 2 distinct content hashes, growing once per 5-minute tick.
    prior_rows = [p for p in existing if _identity(p) == ident]
    if prior_rows:
        if any(p.content_sha256 == new.content_sha256 for p in prior_rows):
            return IngestResult("duplicate", existing, actionable=False)
        # Describe the transition from the MOST RECENT payload, which is the
        # one an operator is being asked to adjudicate against.
        prior = prior_rows[-1]
        return IngestResult(
            "conflict",
            [*existing, new],
            actionable=True,
            message=(
                f"{'/'.join(ident)} already recorded with a different payload "
                f"({prior.content_sha256[:12]} -> {new.content_sha256[:12]}): "
                f"{prior.outcome} -> {new.outcome}. Both retained; adjudicate."
            ),
        )
    return IngestResult("appended", [*existing, new], actionable=new.actionable)
