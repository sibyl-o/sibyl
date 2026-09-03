"""A9 §6.3/§7.5 artifact mechanism: canonical JSON, sha256-sealed atomic
writes, the §7.5 parameter-set sha, and the §6.3 manifest shape.

Pure except :func:`write_sealed`, the one I/O function. The §7.5 parameter
set itself — every §4.1 table value, the §4.3 seeds and index allocation,
``Δ_detect``, the ``FF_gate`` acceptance interval, and the ``POW`` floor —
is assembled ONLY by the orchestrating driver (a later task); this module
never hardcodes a §4.1 literal. The one thing this module DOES enforce is
the §7.5 exclusion: the binding cell is an output of the derivation, never
a parameter, so :func:`parameter_set_sha` refuses a parameter set that
carries a ``binding_cell`` key anywhere in its structure.

Canonical JSON is the attempt-identity substrate: §7.5 requires that
"parameter identity across attempts is checkable from the artifacts rather
than asserted", which only holds if the same parameter set always encodes
to the same bytes — regardless of dict insertion order, and regardless of
which process or attempt built the dict. :func:`canonical_json` pins that
encoding; the convention must never change once real artifacts exist under
it, because a change would silently sever every prior attempt's sha from
a re-derivation of the same parameters.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

__all__ = [
    "build_manifest",
    "canonical_json",
    "parameter_set_sha",
    "write_sealed",
]

#: The §7.5 guard key: an output of the derivation (the nuisance-grid cell
#: that bound τ_min), never an operator-choosable parameter. Any parameter
#: dict carrying this key anywhere in its structure is refused.
_BINDING_CELL_KEY = "binding_cell"


def canonical_json(obj: Any) -> str:
    """The canonical JSON encoding: sorted keys, compact ``(",", ":")``
    separators, no whitespace, ``allow_nan=False``.

    Floats are serialized by ``json.dumps``'s own encoder, which in CPython
    is ``float.__repr__`` (the shortest string that round-trips) — the same
    text ``repr(x)`` produces. That is a fact about this Python's ``json``
    module, not a choice re-implemented here: reimplementing float
    formatting would risk drifting from what ``json.loads`` reads back, and
    the pinned contract is byte-stability across dict insert orders and
    across processes, not any particular float-formatting algorithm. See
    ``test_canonical_json_float_matches_repr`` for the pin.

    **§7.5's "fixed decimal formatting", reconciled.** Repr-shortest IS a
    fixed decimal formatting: for a given double there is exactly ONE
    shortest decimal string that round-trips, so the encoding is total,
    deterministic and injective on floats — the same value always produces
    the same bytes, in any process, under any dict insert order. §7.5's
    registered PURPOSE for that clause is byte-checkable parameter identity
    across attempts, and that is precisely what this serves; the clause
    excludes a *variable* formatting (``%g`` at a runtime-chosen precision,
    a locale-sensitive separator), not this one.

    ``allow_nan=False`` fails CLOSED at the sealing boundary: Python's
    default emits the bare tokens ``NaN``/``Infinity``/``-Infinity``, which
    are not JSON and which any non-Python reader of these artifacts of
    record rejects. The ``finite_or_none`` guards on the driver's side stay
    — they map an UNMEASURABLE quantity to an honest ``null`` — but a
    non-finite value that reaches here despite them must raise rather than
    be sealed as an unparseable artifact.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def write_sealed(path: Path, obj: Any) -> str:
    """Write ``obj`` as canonical JSON to ``path``, sha256-sealed.

    Atomic: writes to a ``.tmp`` sibling in the SAME directory as ``path``
    (cross-device rename safety — ``os.replace`` is only atomic within one
    filesystem), fsyncs it, then ``os.replace``s it onto ``path``. A reader
    can never observe a torn write: ``path`` either doesn't exist yet, or
    holds the complete prior content, or holds the complete new content —
    never a partial write. Creates parent directories as needed (the
    ``data/research/rsi_a9_c4/`` artifact tree does not pre-exist).

    Returns the sha256 hex digest of the exact bytes written — the digest
    :func:`build_manifest` records for this artifact.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = canonical_json(obj).encode("utf-8")
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return hashlib.sha256(payload).hexdigest()


def _contains_key(obj: Any, key: str) -> bool:
    """Recursively search ``obj`` (dicts/lists/tuples) for ``key`` at any
    dict level. Used only to enforce the §7.5 binding-cell exclusion —
    not a general-purpose utility, deliberately unexported."""
    if isinstance(obj, dict):
        if key in obj:
            return True
        return any(_contains_key(v, key) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_key(v, key) for v in obj)
    return False


def parameter_set_sha(params: dict[str, Any]) -> str:
    """The §7.5 parameter-set sha: sha256 hex of :func:`canonical_json`
    over ``params``.

    Raises ``ValueError`` if ``"binding_cell"`` appears as a key anywhere
    in ``params`` (top-level or nested) — §7.5 is explicit that the binding
    cell is an output of the derivation, not a parameter, and a parameter
    set that smuggled it in would make the identity check circular (the
    sha would then depend on the very quantity the derivation has not yet
    produced when the parameter set is first fixed).
    """
    if _contains_key(params, _BINDING_CELL_KEY):
        raise ValueError(
            "parameter_set_sha: 'binding_cell' must not appear in the parameter "
            "set — it is an output of the derivation (§7.5), never a parameter"
        )
    return hashlib.sha256(canonical_json(params).encode("utf-8")).hexdigest()


def build_manifest(
    *,
    artifacts: dict[str, str],
    binding_cell: float | None,
    param_sha: str,
    attempt: int,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The §6.3 ``manifest.json`` record for one attempt.

    ``artifacts`` maps artifact filename to its :func:`write_sealed`
    sha256. ``binding_cell`` is the §3.3 cell the derivation's argmax
    selected (``None`` before it is known — e.g. a ``STRUCTURAL_REFUSAL``
    attempt that never reached derivation). ``param_sha`` is the
    :func:`parameter_set_sha` of the attempt's parameter set. ``metadata``
    is a freeform slot for whatever else an attempt's record carries (the
    driver's probe numbers, the frozen-surface sha table, ...); it defaults
    to an empty dict rather than ``None`` so every manifest has the same
    key shape regardless of attempt.

    Both ``artifacts`` and ``metadata`` are shallow-copied into the
    returned dict so a caller's later mutation of the dict it passed in
    cannot reach back into an already-built manifest.
    """
    return {
        "artifacts": dict(artifacts),
        "binding_cell": binding_cell,
        "param_sha": param_sha,
        "attempt": attempt,
        "metadata": dict(metadata) if metadata is not None else {},
    }
