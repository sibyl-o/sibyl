"""A crypto validate's spec must come from a recorded hunt cycle (ADR-032 Amendment
2026-10-29 (c); PR #2758 fold 2, tau M2).

WHY. For crypto the holdout certifies generator non-adaptivity only (the steering ban,
:mod:`sibyl.research.hunt_crypto_steering`): no generator-facing text names it, so no spec
was chosen with it in view. That claim holds for a spec the GENERATOR proposed. A spec an
operator writes by hand reaches ``run_spec --validate`` without passing any generator
chokepoint, and its author may have seen the holdout in aggregate (the exposure audit,
``docs/process/2026-10-29-crypto-holdout-exposure.md``). So a crypto validate charge names
the cycle run dir its spec came from, and freeze verifies it before any charge.

THE CHECK (:func:`cycle_provenance`, called by ``hunt.freeze`` for a crypto charge). Every
file is read through ``hunt_cycle.RunDir.read`` (its bytes must match the run dir's own
append-only manifest):

1. ``run.json`` exists and names the domain ``crypto``;
2. ``generate/request.json`` is the recorded generator request: ``role`` ``generator``, and
   its recorded ``digest`` is the digest of the recorded request; its system text and its
   rendered prompt pass the steering ban NOW (a cycle recorded before the ban, or a request
   that names the holdout, does not certify anything);
3. ``generate/reply.text.md`` (the generator's raw reply) parses
   (``hunt_spec.parse_generator_output``) to a spec list holding THIS spec, byte for byte
   in the cycle's canonical JSON (``hunt_packets.canonical_json``);
4. ``survivors.jsonl`` holds exactly one crypto row whose ``spec_sha256`` is this spec's
   canonical sha256, and the file at its ``spec_path`` is those bytes (the cycle's dry
   survivor, the row freeze is handed).

Anything else refuses :data:`CRYPTO_SPEC_NOT_FROM_CYCLE` before any ledger read (no charge,
no row). Since fold 5 it is the FIRST step of ``hunt.freeze`` (before ``freeze_problems``),
so a hand-written crypto spec writes no row of ANY kind: not even the ABANDONED /
``UNDECIDABLE_AT_FREEZE`` graveyard row an undecidable spec is recorded with. The charge
records :func:`cycle_provenance`'s result as ``reason_detail.provenance``
(``{"source": "cycle", "run_dir", "run_id", "spec_id", "spec_sha256",
"generator_request_sha256", "generator_reply_sha256", "survivors_sha256"}``), which is NOT
in ``verdicts.GENERATOR_REASON_DETAIL_FIELDS`` (no generator-facing reader sees it).

WHAT IT DOES NOT PROVE. The run dir is a local directory the operator owns: the check binds
the spec to a manifested, digest-consistent generator request and reply, not to a signed
attestation. A forged run dir (a hand-written reply plus a manifest) is outside its power;
an honest manual spec, a spec edited after the cycle, a non-survivor and a cycle recorded
before the ban are inside it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sibyl.research import hunt, hunt_cycle
from sibyl.research import hunt_crypto_steering as steering
from sibyl.research import hunt_spec as hs
from sibyl.research.hunt_packets import canonical_json

CRYPTO_SPEC_NOT_FROM_CYCLE = "CRYPTO_SPEC_NOT_FROM_CYCLE"
#: The charge's ``reason_detail`` key the result is recorded under.
PROVENANCE = "provenance"
#: The one domain whose validate charge must name its cycle (module docstring).
PROVENANCE_DOMAIN = "crypto"


def _refuse(why: str) -> hunt.SpecRefused:
    return hunt.SpecRefused(f"{CRYPTO_SPEC_NOT_FROM_CYCLE}: {why}")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cycle_provenance(
    run_dir: Path | None, spec: Mapping[str, Any], *, domain: str = PROVENANCE_DOMAIN
) -> dict[str, Any]:
    """The provenance record of ``spec`` from the cycle run dir ``run_dir`` (module
    docstring, THE CHECK), or :class:`hunt.SpecRefused` ``CRYPTO_SPEC_NOT_FROM_CYCLE``.
    ``domain`` is the run's (tests drive a real weather cycle's run dir through it)."""
    if run_dir is None:
        raise _refuse(
            f"a {domain} validate names the cycle run dir its spec came from (run_spec"
            " --from-cycle RUN_DIR): a hand-written spec never passed the generator's"
            " steering ban, so its charge cannot claim generator non-adaptivity"
        )
    root = Path(run_dir)
    if not (root / "run.json").is_file():  # RunDir() would create the directory
        raise _refuse(f"{root} is not a cycle run dir (no run.json)")
    rd = hunt_cycle.RunDir(root)
    try:
        info = json.loads(rd.read("run.json"))
        if not isinstance(info, Mapping) or info.get("domain") != domain:
            raise _refuse(f"{root} is a {info.get('domain')!r} cycle, not {domain!r}")
        recorded = json.loads(rd.read("generate/request.json"))
        req = hunt_cycle.LlmRequest(**recorded["request"])
        if req.role != "generator" or req.digest() != recorded.get("digest"):
            raise _refuse("generate/request.json is not a recorded generator request")
        for where, text in (("its system prompt", req.system), ("its prompt", req.prompt)):
            try:
                steering.check_generator_text(text, domain=domain, where=where)
            except steering.CryptoHoldoutSteering as exc:
                raise _refuse(f"the cycle's generator request fails the steering ban: {exc}")
        reply = rd.read("generate/reply.text.md")
        text = canonical_json(dict(spec))
        want = _sha(text)
        survivors = [json.loads(x) for x in rd.read("survivors.jsonl").splitlines() if x.strip()]
        rows = [r for r in survivors if r.get("spec_sha256") == want]
        if len(rows) != 1 or rows[0].get("domain") != domain:
            raise _refuse(f"{len(rows)} {domain} dry-survivor rows of {root} carry this spec's"
                          " canonical sha256 (it must be exactly one)")  # fmt: skip
        row = rows[0]
        if rd.read(str(row["spec_path"])) != text:
            raise _refuse(f"{row['spec_path']} is not this spec's canonical bytes")
        if not any(canonical_json(p) == text for p in hs.parse_generator_output(reply)):
            raise _refuse("the generator's recorded reply does not hold this spec")
    except hunt.SpecRefused:
        raise
    except (hunt_cycle.CycleError, hs.GeneratorOutputError, OSError, ValueError, KeyError,
            TypeError, AttributeError) as exc:  # fmt: skip
        raise _refuse(f"{root}: {type(exc).__name__}: {exc}") from None
    return {
        "source": "cycle",
        "run_dir": str(root),
        "run_id": info.get("run_id"),
        "spec_id": row.get("spec_id"),
        "spec_sha256": want,
        "generator_request_sha256": rd.recorded_sha("generate/request.json"),
        "generator_reply_sha256": rd.recorded_sha("generate/reply.text.md"),
        "survivors_sha256": rd.recorded_sha("survivors.jsonl"),
    }


def charge_detail(
    spec: Mapping[str, Any], kind: str, run_dir: Path | None
) -> dict[str, Any]:  # fmt: skip
    """What ``hunt.freeze`` adds to a charge row for ``run_dir`` (``run_spec
    --from-cycle``): a crypto VALIDATE must name a cycle (else refused); a crypto forward
    charge records one when named; any other domain names none (refused when it does, so
    no flag is silently ignored) and adds nothing."""
    domain = str(spec.get("domain") or "")
    if domain != PROVENANCE_DOMAIN:
        if run_dir is not None:
            raise _refuse(f"a {domain} charge records no cycle provenance (crypto only)")
        return {}
    if run_dir is None and kind != "validate":
        return {}
    return {PROVENANCE: cycle_provenance(run_dir, spec, domain=PROVENANCE_DOMAIN)}
