"""Render a day's probe results as an operator-facing digest.

Built because nfl stopped producing predictions on 2026-07-08 and nobody noticed
for seven weeks. The detector already existed — ``LedgerProbe`` reports "3 of 7
domains have 0 settled rows" — but nothing scheduled it and nothing rendered it
where a human would look. The gap was consumption, not detection.

The failure being guarded is therefore SILENCE, and three rules follow from it:

* **An empty run is not a clean run.** :func:`worst_severity` of nothing is
  ``ERROR``, not ``OK``. "No probe reported" and "every probe passed" must never
  render the same way; reading the first as the second is what let nfl die.
* **A probe that did not report is NAMED.** The caller passes the probes it
  expects, and anything missing appears in the digest as missing.
* **ERROR outranks CRITICAL**, per ``probe.py``: a broken instrument means you
  cannot rule the fire out, which is worse than a fire you can see.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

#: worst first. ERROR above CRITICAL is deliberate — see the module docstring.
SEVERITY_ORDER: tuple[str, ...] = ("ERROR", "CRITICAL", "WARN", "NOTE", "OK")

_ABOVE_OK = {"ERROR", "CRITICAL", "WARN"}


def worst_severity(severities: Iterable[str]) -> str:
    """The most serious severity present.

    Returns ``ERROR`` for an empty input: a run in which nothing reported has
    not established that anything is well.
    """
    seen = [s for s in severities if s in SEVERITY_ORDER]
    if not seen:
        return "ERROR"
    return min(seen, key=SEVERITY_ORDER.index)


def _fmt_measured(measured: Mapping[str, Any] | None, limit: int = 3) -> list[str]:
    if not measured:
        return []
    out = []
    for k, v in list(measured.items())[:limit]:
        text = ", ".join(str(x) for x in v) if isinstance(v, (list, tuple)) else str(v)
        out.append(f"      {k} = {text[:110]}")
    return out


def render_digest(
    probe_results: Sequence[Mapping[str, Any]],
    *,
    expected_probes: Sequence[str] = (),
    header: str | None = None,
) -> str:
    """A compact daily summary an operator reads in one screen.

    Clean probes get one line each; only findings above OK are expanded, or the
    signal drowns in routine green. Every expanded finding carries its measured
    numbers, per the convention that a verdict without the numbers it divided
    cannot be audited.
    """
    reported = {str(p.get("probe")): p for p in probe_results}
    missing = [name for name in expected_probes if name not in reported]

    severities = [str(p.get("severity")) for p in probe_results]
    if missing:
        severities.append("ERROR")
    worst = worst_severity(severities)

    lines: list[str] = []
    ok_names = sorted(n for n, p in reported.items() if p.get("severity") == "OK")
    summary = f"{worst} — {len(reported)} probe(s) reported"
    if missing:
        summary += f", {len(missing)} DID NOT REPORT"
    lines.append(summary)
    if header:
        lines.append(header)
    lines.append("")

    for name in missing:
        lines.append(f"  MISSING  {name}: did not report")

    for name in sorted(
        reported,
        key=lambda n: SEVERITY_ORDER.index(
            str(reported[n].get("severity"))
            if str(reported[n].get("severity")) in SEVERITY_ORDER
            else "OK"
        ),
    ):
        p = reported[name]
        sev = str(p.get("severity"))
        if err := p.get("error"):
            lines.append(f"  {sev}  {name}: probe errored — {err}")
        elif skipped := p.get("skipped"):
            lines.append(f"  {sev}  {name}: skipped — {skipped}")
        elif sev == "OK":
            continue
        else:
            lines.append(f"  {sev}  {name}")
        # Findings are rendered UNDER the header above rather than skipped with
        # it. `run_probes` accumulates findings as they arrive precisely so the
        # answers a probe gave before dying survive ("if it raises on its fourth
        # question, the three answers it already yielded are real and must
        # survive"), and this loop used to `continue` past them the moment
        # `error` was set — printing "probe errored" while discarding the fire it
        # had already seen. During an incident the probe most likely to crash is
        # the one nearest the problem, so those are the findings that matter most.
        for f in p.get("findings") or []:
            if str(f.get("severity")) not in _ABOVE_OK:
                continue
            lines.append(f"    - {f.get('headline')}")
            lines.extend(_fmt_measured(f.get("measured")))
            if remedy := f.get("remedy"):
                lines.append(f"      -> {str(remedy)[:160]}")

    if ok_names:
        lines.append("")
        lines.append(f"  OK: {', '.join(ok_names)}")
    return "\n".join(lines)
