"""The hunt rule library (PLAN.md §20, ruling #1): a small catalog of PARAMETRISED harness
rules a ``hunt-spec-1`` spec names, so the generator writes parameters, never code.

A spec names a catalog entry and supplies its parameters in ``signal``::

    "signal": {
      "kind": "rule_ref",
      "rule_ref": "sibyl.research.hunt_rules:band_ttc_side",
      "params": {"side": "YES", "ask_lo_c": 41, "ask_hi_c": 60,
                 "ttc_lo_h": 24, "ttc_hi_h": 48, "require_two_sided": true},
      "logic": "free prose, never read"
    }

:func:`rule_for` is the ONE binding: it reads ``signal.rule_ref`` and ``signal.params``
(plus ``trade_rule.size``), validates them against the catalog (``_ENTRIES``, read through
:func:`catalog` / :func:`lookup`) and returns a plain
harness :data:`~sibyl.research.hunt.Rule` (``rows -> [(ticker, side, size)]``) whose
closure holds the validated values, so the harness's rule identity
(:func:`~sibyl.research.hunt.rule_ast_digest`: the docstring-blind AST of the rule and of
its whole module + closure cells + the same-module helpers it reaches) fingerprints the
parameters. Anything it cannot bind (an unknown name, a missing, extra or ill-typed
parameter, an inverted band) is refused with :class:`~sibyl.research.hunt.SpecRefused`;
nothing is defaulted or ignored. It is pure: no I/O, no clock, no database.
``scripts/hunt/run_spec.py`` loads a ``sibyl.research.hunt_rules:<name>`` ``--rule``
through this same function, so the cycle and the freeze bind a spec identically.

Semantics shared by every entry (the harness is the authority on fills, PLAN §20 #8):

* A rule sees only :class:`~sibyl.research.hunt.DecisionRow` (the latest quote observed
  strictly before ``decision_ts``, and the decision's ``features``, stamped before it).
* A price band is on the ASK OF THE SIDE BOUGHT in the visible quote
  (:meth:`~sibyl.research.hunt.Snapshot.ask`): YES at ``yes_ask``, NO at ``100 -
  yes_bid``, both edges INCLUSIVE (the generator's ``BETWEEN lo AND hi``). The harness
  fills at the NEXT snapshot's ask, which may lie outside the band.
* ``require_two_sided`` is the sandbox's ``two_sided``: ``yes_bid >= 1 AND yes_ask <= 99
  AND yes_ask > yes_bid``.
* Every trade is ``trade_rule.size`` contracts (default 1, as the harness's
  :func:`~sibyl.research.hunt.declared_size`).
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from sibyl.research.hunt import SIDES, DecisionRow, Rule, Snapshot, SpecRefused

#: The module a catalog ``rule_ref`` names: ``f"{MODULE}:{name}"``.
MODULE = "sibyl.research.hunt_rules"
#: The spec-problem code every binding refusal starts with (``"RULE_REF:<reason>"``), the
#: code ``hunt_spec`` V7 uses for ``signal.rule_ref``. A refusal while a bound rule RUNS
#: (a decision with neither ``ttc_h`` nor ``close_ts``) is a run refusal: no code.
PROBLEM_CODE = "RULE_REF"


def _refuse(reason: str) -> SpecRefused:
    return SpecRefused(f"{PROBLEM_CODE}:{reason}")


_SIDE = {"type": "enum", "values": list(SIDES), "doc": "the side bought: YES or NO"}
_ASK_LO = {
    "type": "int", "min": 1, "max": 99,
    "doc": "lowest ask of the side bought, cents, inclusive (NO's ask is 100 - yes_bid)",
}  # fmt: skip
_ASK_HI = {
    "type": "int", "min": 1, "max": 99,
    "doc": "highest ask of the side bought, cents, inclusive; ask_lo_c <= ask_hi_c",
}  # fmt: skip
_TWO = {
    "type": "bool",
    "doc": "trade only a two-sided visible book (yes_bid >= 1, yes_ask <= 99, ask > bid)",
}  # fmt: skip


def two_sided(q: Snapshot) -> bool:
    """The sandbox's ``two_sided``: ``yes_bid >= 1 AND yes_ask <= 99 AND yes_ask > yes_bid``."""
    return (
        q.yes_bid is not None and q.yes_ask is not None
        and q.yes_bid >= 1 and q.yes_ask <= 99 and q.yes_ask > q.yes_bid
    )  # fmt: skip


_THRESHOLD = re.compile(r"T\d+(?:\.\d+)?")


def is_threshold_strike(ticker: str) -> bool:
    """A Kalshi threshold (``T``) strike: the ticker's LAST ``-`` segment, after at least
    two others, is ``T<number>`` (``KXHIGHCHI-26OCT21-T74``). The letter says nothing about
    the tail's direction (``T74`` can be "73 or below"): both tails match."""
    parts = ticker.split("-")
    return len(parts) >= 3 and _THRESHOLD.fullmatch(parts[-1]) is not None


def _close(row: DecisionRow) -> datetime:
    raw = row.features.get("close_ts")
    if raw is None:
        raise SpecRefused(
            f"band_ttc_side: decision {row.decision_id} has neither features['ttc_h']"
            f"[{row.ticker!r}] nor features['close_ts'] (the view must stamp each"
            " decision's time to close)"
        )
    if isinstance(raw, datetime):
        t = raw
    else:
        try:
            if not isinstance(raw, str):
                raise ValueError(raw)
            t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise SpecRefused(
                f"band_ttc_side: features['close_ts'] {raw!r} is not an ISO timestamp"
            ) from None
    if t.tzinfo is None:
        raise SpecRefused(f"band_ttc_side: features['close_ts'] {raw!r} has no zone")
    return t


def ttc_hours(row: DecisionRow) -> float:
    """The decision's time to close in hours. The view's OWN ``features["ttc_h"][ticker]``
    when it stamps one (weather: the sandbox's ``ttc_h``, the quantity the generator's kill
    query bands; one derivation, so the rule and the query agree by construction), else
    ``features["close_ts"]`` minus the visible quote's ``observed_at``. A ``ttc_h`` that is
    not a ticker -> hours mapping, or whose value for this ticker is not a finite number,
    refuses the run; another ticker's entry is never read. Neither: refuses the run."""
    by_ticker = row.features.get("ttc_h")
    if by_ticker is not None:
        if not isinstance(by_ticker, Mapping):
            raise SpecRefused(
                f"band_ttc_side: decision {row.decision_id} features['ttc_h'] {by_ticker!r}"
                " is not a mapping of ticker -> hours"
            )
        if row.ticker in by_ticker:
            raw = by_ticker[row.ticker]
            real = isinstance(raw, int | float) and not isinstance(raw, bool)
            if not (real and math.isfinite(raw)):
                raise SpecRefused(
                    f"band_ttc_side: decision {row.decision_id} features['ttc_h']"
                    f"[{row.ticker!r}] {raw!r} is not a finite number of hours"
                )
            return float(raw)
    return (_close(row) - row.quote.observed_at).total_seconds() / 3600.0


def _band_ttc_side(
    side: str, ask_lo_c: int, ask_hi_c: int, ttc_lo_h: float, ttc_hi_h: float,
    require_two_sided: bool, size: int,
) -> Rule:  # fmt: skip
    def band_ttc_side(rows: Sequence[DecisionRow]) -> list[tuple[str, str, int]]:
        out: list[tuple[str, str, int]] = []
        for r in rows:
            ask, _ = r.quote.ask(side)
            if ask is None or not ask_lo_c <= ask <= ask_hi_c:
                continue
            if require_two_sided and not two_sided(r.quote):
                continue
            if ttc_lo_h <= ttc_hours(r) < ttc_hi_h:
                out.append((r.ticker, side, size))
        return out

    return band_ttc_side


def _tail_geometry_side(
    side: str, ask_lo_c: int, ask_hi_c: int, require_two_sided: bool, size: int
) -> Rule:
    def tail_geometry_side(rows: Sequence[DecisionRow]) -> list[tuple[str, str, int]]:
        out: list[tuple[str, str, int]] = []
        for r in rows:
            if not is_threshold_strike(r.ticker):
                continue
            ask, _ = r.quote.ask(side)
            if ask is None or not ask_lo_c <= ask <= ask_hi_c:
                continue
            if require_two_sided and not two_sided(r.quote):
                continue
            out.append((r.ticker, side, size))
        return out

    return tail_geometry_side


def _ask_band(p: Mapping[str, Any]) -> list[str]:
    if p["ask_lo_c"] > p["ask_hi_c"]:
        return [f"signal.params ask band [{p['ask_lo_c']}, {p['ask_hi_c']}] is inverted"]
    return []


def _ttc_band(p: Mapping[str, Any]) -> list[str]:
    out = _ask_band(p)
    if not p["ttc_lo_h"] < p["ttc_hi_h"]:
        out.append(f"signal.params ttc band [{p['ttc_lo_h']}, {p['ttc_hi_h']}) is empty")
    return out


#: The catalog: name -> (doc, parameter schema, cross-parameter check, factory). Read it
#: through :func:`catalog` (a JSON copy) or :func:`lookup`.
_Entry = tuple[str, dict[str, dict[str, Any]], Callable[..., list[str]], Callable[..., Rule]]
_ENTRIES: dict[str, _Entry] = {
    "band_ttc_side": (
        "Buy `side` on every visible ticker whose ask for that side is in [ask_lo_c, "
        "ask_hi_c] (inclusive) and whose time to close in hours, ttc_h, is in [ttc_lo_h, "
        "ttc_hi_h) (half-open). ttc_h is the decision's own features['ttc_h'][ticker] when "
        "the view stamps it (weather: the sandbox's ttc_h column, hours from the quote to "
        "the local-standard end of the target day, the same ttc_h a SQL kill query bands), "
        "else features['close_ts'] (a zoned ISO timestamp) minus the visible quote's "
        "observed_at; a decision with neither refuses the run. Example (G1): YES, 41-60c, "
        "24 <= ttc_h < 48.",
        {
            "side": _SIDE,
            "ask_lo_c": _ASK_LO,
            "ask_hi_c": _ASK_HI,
            "ttc_lo_h": {"type": "number", "doc": "lowest time to close, hours, inclusive"},
            "ttc_hi_h": {
                "type": "number",
                "doc": "time to close upper bound, hours, EXCLUSIVE; ttc_lo_h < ttc_hi_h",
            },
            "require_two_sided": _TWO,
        },  # fmt: skip
        _ttc_band,
        _band_ttc_side,
    ),
    "tail_geometry_side": (
        "Buy `side` on every visible THRESHOLD-strike ticker (last segment T<number>, "
        "either tail: the letter carries no direction) whose ask for that side is in "
        "[ask_lo_c, ask_hi_c] (inclusive). Bracket (B) strikes are never traded. Example "
        "(G3): NO, 81-95c (NO's ask = 100 - yes_bid).",
        {"side": _SIDE, "ask_lo_c": _ASK_LO, "ask_hi_c": _ASK_HI, "require_two_sided": _TWO},
        _ask_band,
        _tail_geometry_side,
    ),
}


def catalog() -> list[dict[str, Any]]:
    """The catalog as plain JSON, one entry per rule: ``name``, ``rule_ref``, ``doc`` and
    ``params`` (name -> ``{type: enum|int|number|bool, doc, values?|min?|max?}``). Every
    parameter is REQUIRED and no other key is accepted. A copy: editing it changes nothing."""
    return [
        {"name": name, "rule_ref": f"{MODULE}:{name}", "doc": doc,
         "params": copy.deepcopy(schema)}
        for name, (doc, schema, _check, _factory) in _ENTRIES.items()
    ]  # fmt: skip


def lookup(name: str) -> dict[str, Any]:
    """One catalog entry by name (as :func:`catalog`); an unknown name is refused."""
    for entry in catalog():
        if entry["name"] == name:
            return entry
    raise _refuse(f"rule {name!r} is not in the hunt_rules catalog {sorted(_ENTRIES)}")


def _param_problem(key: str, value: Any, schema: Mapping[str, Any]) -> str | None:
    kind = schema["type"]
    where = f"signal.params.{key} {value!r}"
    if kind == "enum":
        return None if value in schema["values"] and type(value) is str else (
            f"{where} is not one of {schema['values']}"
        )  # fmt: skip
    if kind == "bool":
        return None if type(value) is bool else f"{where} is not a bool"
    if kind == "int":
        if type(value) is not int:
            return f"{where} is not an int"
        if not schema["min"] <= value <= schema["max"]:
            return f"{where} is not in [{schema['min']}, {schema['max']}]"
        return None
    real = isinstance(value, int | float) and not isinstance(value, bool)
    return None if real and math.isfinite(value) else f"{where} is not a finite number"


def rule_for(spec: Mapping[str, Any]) -> Rule:
    """The harness rule ``spec`` names, bound to its validated ``signal.params`` and
    ``trade_rule.size``. Pure and deterministic; every problem refuses
    (:class:`~sibyl.research.hunt.SpecRefused`, all problems in one reason)."""
    if not isinstance(spec, Mapping):
        raise _refuse("hunt_rules: spec is not a mapping")
    signal = spec.get("signal")
    if not isinstance(signal, Mapping):
        raise _refuse("hunt_rules: signal is not a mapping")
    ref = signal.get("rule_ref")
    prefix = f"{MODULE}:"
    if not (isinstance(ref, str) and ref.startswith(prefix)):
        raise _refuse(f"signal.rule_ref {ref!r} is not {MODULE}:<name>")
    name = ref[len(prefix) :]
    if name not in _ENTRIES:
        lookup(name)  # raises: not in the catalog
    _doc, schema, check, factory = _ENTRIES[name]
    params = signal.get("params")
    if not isinstance(params, Mapping):
        raise _refuse(f"{name}: signal.params is not a mapping ({params!r})")
    problems: list[str] = []
    missing = sorted(set(schema) - set(params))
    extra = sorted(str(k) for k in set(params) - set(schema))
    if missing:
        problems.append(f"signal.params missing {missing}")
    if extra:
        problems.append(f"signal.params unknown {extra}")
    for key in sorted(set(schema) & set(params)):
        p = _param_problem(key, params[key], schema[key])
        if p:
            problems.append(p)
    trade = spec.get("trade_rule") or {}
    size = trade.get("size", 1) if isinstance(trade, Mapping) else None
    if type(size) is not int or size < 1:
        problems.append(f"trade_rule.size {size!r} is not a positive int")
    if not problems:
        problems = check(params)
    if problems:
        raise _refuse(f"{name}: " + "; ".join(problems))
    bound: dict[str, Any] = {
        k: float(params[k]) if schema[k]["type"] == "number" else params[k] for k in schema
    }
    return factory(**bound, size=size)
