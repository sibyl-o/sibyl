"""The weather book SERVES the registry's paper_active θ (RSI S3, production serving).

A θ of the ``weather_logit_blend`` family is a transform, not a model: per event,
``p = σ(a·logit(incumbent) + b·logit(mid_yes))`` over the priced legs, renormalised to
the mass the rest-of-ladder cell leaves (``weather_predictor.predict_event``). So the book
keeps loading its pinned parent (``model_dir = models/weather_v2``) and, when the registry's
``paper_active`` weather row is a θ of the committed family, this module turns the
incumbent's cells and the market's mids into θ's P(YES) at decision time.

WHAT IS SERVED, and how it matches what was validated:

- **One θ, resolved by digest** (:func:`resolve_served_theta`). The row's
  ``metrics.config_hash`` is looked up among the committed family's predictors, never
  read from its hyperparams; the digest is recomputed by the running code; and the
  parent must still be production. The live gate resolves its θ through the same
  function (``weather_predictor.committed_predictor``).
- **One snapshot per event per cycle**, built the way the ``weather_baseline`` cohort
  records a pass and the scorer reads it back: a leg is PRICED when the incumbent has a
  P(YES) for it (directional's ``_get_prediction``, the number the book acts on) AND the
  book holds a recordable touch (``baseline_observations.is_recordable_touch``); its mid
  is ``weather_fitness._yes_mid``; every other known leg is in the rest-of-ladder cell,
  built by the scorer's own helpers (``weather_fitness.has_rest_cell`` /
  ``rest_cell_mass``). The ladder is computed once per (event, ladder generation), at the
  first leg the book evaluates, after the weather wrapper has warmed that city's
  forecast.
- **Quoted legs only.** A leg with no θ cell (unquoted, refused by the incumbent, or in an
  event θ cannot transform) gets NO entry. The incumbent's price is never served in its
  place: one leg at the incumbent and its siblings at θ is not a distribution.
- **The validated regime only.** θ was scored on passes before
  ``weather_fitness.FORECAST_CUTOFF_LOCAL`` on the event's local date, DAILY_HIGH only. At
  or after the cutoff the event takes no new entries.

WHAT IS NEVER TOUCHED. θ never writes the model's ``_cell_memo``. The baseline recorder
reads it (``LiveTrader._weather_ladder_index``), and the cohort, the tournament and the
S2' live gate must keep recording the INCUMBENT's cells: a cohort of θ's own numbers
would score θ on top of θ. Everything θ computes lives here, in its own per-cycle memo.

HOLD (fail closed). The registry unreadable, a θ the running code cannot reproduce
(digest), the parent no longer production, a paper_active row that is not a family θ, or
a θ this process served that has left paper_active (a demotion, picked up the next
cycle): no NEW weather entries. Exits run as today, on the incumbent, because an exit
only reduces risk. A HOLD is a state, never an exception, so it never reaches the kill
switch's error count. The book starts in HOLD until its first registry read, and a θ
configured but unresolvable at startup holds instead of crashing.

NO paper_active ROW: the incumbent, exactly as before (:meth:`ThetaServer.serve` returns
None and the directional path is unchanged).

THE CAPABILITY FILE (S3c). Every reload writes what the book serves to a per-book JSON
file (:data:`DEFAULT_CAPABILITY_PATH`), atomically. The single-look canary's read-only
graduation readiness reads it (:func:`served_matches`): ``served`` is True only when a
fresh file names exactly the paper_active θ.
"""

from __future__ import annotations

import json
import logging
import math
import os
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DOMAIN = "weather"
#: The one registry tier a weather θ is served from (``serving.SERVED_TIERS``).
SERVED_TIER = "paper_active"
#: The attestation a θ-served prediction carries (``prob_convention.KNOWN_ATTESTATIONS``):
#: θ's output for a leg is P(YES) of that leg's cell, the event the contract settles on.
SERVING_ATTESTATION = "weather.logit_blend_theta_cell"
#: ``predict_full``-output and ``signal.metadata`` key carrying the served θ's identity
#: and the incumbent's P(YES) for the leg.
THETA_SERVED_KEY = "theta_served"
#: ``[domains.weather]`` keys: the opt-in, and where the capability file goes.
CONFIG_KEY = "serve_registry_theta"
CAPABILITY_PATH_KEY = "serving_capability_path"
#: The paper weather book's capability file, relative to the repo root (every unit runs
#: there: each unit's ``WorkingDirectory`` is the checkout).
DEFAULT_CAPABILITY_PATH = Path("data/serving/paper_weather.json")
CAPABILITY_SCHEMA = 1
#: A capability file older than this says nothing about what is served now. The book
#: rewrites it every poll cycle (300 s on the paper weather book).
CAPABILITY_MAX_AGE = timedelta(minutes=30)


class Mode(StrEnum):
    """What the book serves for weather this cycle."""

    INCUMBENT = "incumbent"
    THETA = "theta"
    HOLD = "hold"


@dataclass(frozen=True)
class ServedTheta:
    """The θ the book serves: its registry identity and the predictor its digest names."""

    model_id: str
    model_version: int
    digest: str
    predictor: dict[str, Any] = field(compare=False, repr=False)
    #: The registry row's artifact path, as read with the row: the ledger mints θ's
    #: identity from the stamp, never from a second registry lookup.
    model_dir: str | None = field(default=None, compare=False)

    def stamp(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "predictor_digest": self.digest,
            "model_dir": self.model_dir,
        }


@dataclass(frozen=True)
class Resolution:
    """The registry read's answer: the mode, a stable code, and why."""

    mode: Mode
    code: str
    reason: str
    theta: ServedTheta | None = None


@dataclass(frozen=True)
class Served:
    """``serve``'s answer for one leg: the prediction to price with, and whether a NEW
    entry may be taken on it. Exits are always evaluated."""

    prediction: Any
    entries_allowed: bool
    code: str


def resolve_served_theta(registry: Any) -> Resolution:
    """What the weather book serves according to ``registry``.

    - no paper_active weather row: INCUMBENT;
    - a paper_active family θ the running code reproduces, with the parent in production:
      THETA;
    - anything else, including a registry that cannot be read: HOLD, with the reason.
    """
    from sibyl.research import weather_predictor as wp

    try:
        holder = registry.get_paper_active(DOMAIN)
        if holder is None:
            return Resolution(
                Mode.INCUMBENT, "no_paper_active", "no paper_active weather row: the incumbent"
            )
        production = registry.get_production(DOMAIN)
        rows = wp._family_rows(registry)
        committed = wp.family_predictors(registry)
    except Exception as exc:  # noqa: BLE001 — an unreadable registry is a HOLD, never a crash
        return Resolution(
            Mode.HOLD, "registry_unreadable", f"registry unreadable: {type(exc).__name__}: {exc}"
        )
    if holder.model_id not in rows:
        return Resolution(
            Mode.HOLD,
            "not_a_family_theta",
            f"paper_active {holder.model_id!r} is not a {wp.FAMILY_TAG} row: this book serves "
            "a θ of the committed family or its pinned parent, never another model",
        )
    found = wp.committed_predictor(rows, committed, holder.model_id)
    if isinstance(found, str):
        return Resolution(Mode.HOLD, "digest_mismatch", found)
    digest, predictor = found
    if production is None or production.model_id != wp.PARENT_MODEL_ID:
        current = production.model_id if production is not None else None
        return Resolution(
            Mode.HOLD,
            "parent_rollover",
            f"paper_active {holder.model_id!r} transforms {wp.PARENT_MODEL_ID}, but production "
            f"is {current!r}",
        )
    try:
        version = int(holder.version)
    except (TypeError, ValueError):
        return Resolution(
            Mode.HOLD, "digest_mismatch", f"{holder.model_id!r} has no integer version"
        )
    theta = ServedTheta(
        holder.model_id, version, digest, predictor, model_dir=str(holder.path or "") or None
    )
    return Resolution(
        Mode.THETA, "served", f"serving {holder.model_id} v{version} ({digest[:16]})", theta
    )


def theta_stamp(metadata: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The served θ's stamp on a signal's metadata (or a prediction's output), or None."""
    if not isinstance(metadata, Mapping):
        return None
    stamp = metadata.get(THETA_SERVED_KEY)
    if not isinstance(stamp, Mapping):
        return None
    model_id = stamp.get("model_id")
    return dict(stamp) if isinstance(model_id, str) and model_id else None


def served_model_id(metadata: Mapping[str, Any] | None) -> str | None:
    """The registry model_id of the θ that priced a signal, or None (the book's own)."""
    stamp = theta_stamp(metadata)
    return str(stamp["model_id"]) if stamp is not None else None


@dataclass
class _Ladder:
    """One event's θ snapshot: contract -> (θ's P(YES), the incumbent's P(YES)), and the
    event's forecast cutoff (UTC), checked again at every leg's decision time."""

    cells: dict[str, tuple[float, float]]
    cutoff: datetime


@dataclass
class _Cycle:
    theta: ServedTheta
    now: datetime
    generation: Any
    legs: dict[str, list[str]]
    event_of: dict[str, str]
    ladders: dict[tuple[str, Any], _Ladder | str] = field(default_factory=dict)
    #: The legs the poll loop feeds this cycle (None: every leg).
    fed: frozenset[str] | None = None


_WEATHER_PARSER: Any = None


def _is_weather(contract_id: str) -> bool:
    """Only weather contracts are served (or held) here; another domain's are untouched."""
    global _WEATHER_PARSER
    try:
        if _WEATHER_PARSER is None:
            from sibyl.domains.weather.parser import WeatherContractParser

            _WEATHER_PARSER = WeatherContractParser()
        return bool(_WEATHER_PARSER.can_handle(contract_id))
    except Exception:  # noqa: BLE001 — a contract the parser cannot judge is held, as weather
        return True


def _event_key(contract_id: str) -> str | None:
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    try:
        key = scalar_bracket_event_id(contract_id)
    except Exception:  # noqa: BLE001 — an unparseable contract is simply not served
        return None
    return key if isinstance(key, str) and key.startswith("WX:") else None


class ThetaServer:
    """The weather book's θ serving sidecar. Every public method is fail-soft: nothing
    here raises into the poll cycle, and every fault ends in a HOLD."""

    def __init__(
        self,
        *,
        registry_factory: Callable[[], Any],
        capability_path: Path | str | None = DEFAULT_CAPABILITY_PATH,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._registry_factory = registry_factory
        self._registry: Any = None
        self._capability_path = Path(capability_path) if capability_path else None
        self._clock = clock or (lambda: datetime.now(UTC))
        self._resolution = Resolution(
            Mode.HOLD, "not_resolved", "no registry read has completed yet"
        )
        #: The last θ this process served: once one has been served, an empty
        #: paper_active tier is a withdrawal (HOLD), never a silent return to the parent.
        self._served_ever: ServedTheta | None = None
        self._predict: Callable[[str], Any] | None = None
        self._quote: Callable[[str], Any] | None = None
        self._cycle: _Cycle | None = None
        #: Per-cycle counts of what each leg was answered (``Served.code``).
        self.codes: Counter[str] = Counter()
        self.reloads = 0

    # ── wiring ──────────────────────────────────────────────────────────────────────

    def bind_predictor(self, predict: Callable[[str], Any]) -> None:
        """The incumbent's prediction for a contract: directional's ``_get_prediction``."""
        self._predict = predict

    def bind_quote(self, quote: Callable[[str], Any]) -> None:
        """The book's quote for a contract, as an ``ObservedQuote`` (or None)."""
        self._quote = quote

    @property
    def resolution(self) -> Resolution:
        return self._resolution

    @property
    def mode(self) -> Mode:
        return self._resolution.mode

    # ── top of cycle ────────────────────────────────────────────────────────────────

    def maybe_reload(self) -> None:
        """Re-read the registry (top of every poll cycle) and write the capability file.

        A demotion, a rollover or an outage is picked up on the very next cycle."""
        try:
            try:
                # Only the PG backend reads the database on every call. Any other backend
                # (JSON) holds a snapshot loaded at construction, so another process's
                # write (the canary's demotion) would never be seen: it is rebuilt, and so
                # re-read, on every reload.
                if self._registry is None or getattr(self._registry, "_backend", None) != "pg":
                    self._registry = self._registry_factory()
                res = resolve_served_theta(self._registry)
            except Exception as exc:  # noqa: BLE001 — a registry that cannot be built holds
                res = Resolution(
                    Mode.HOLD,
                    "registry_unreadable",
                    f"registry unreadable: {type(exc).__name__}: {exc}",
                )
            if res.code == "registry_unreadable":
                # A handle whose reads failed is rebuilt next cycle, never reused.
                self._registry = None
            if res.mode is Mode.INCUMBENT and self._served_ever is not None:
                gone = self._served_ever
                res = Resolution(
                    Mode.HOLD,
                    "theta_withdrawn",
                    f"{gone.model_id} v{gone.model_version} was served by this book and is no "
                    f"longer {SERVED_TIER} ({self._status_of(gone.model_id)}): no new weather "
                    "entries until an operator restarts the book",
                )
            previous, self._resolution = self._resolution, res
            if res.theta is not None:
                self._served_ever = res.theta
            self.reloads += 1
            if (previous.mode, previous.code, previous.theta) != (res.mode, res.code, res.theta):
                log = logger.info if res.mode is not Mode.HOLD else logger.warning
                log(
                    "weather θ serving: %s (%s): %s",
                    res.mode.value.upper(),
                    res.code,
                    res.reason,
                )
        except Exception as exc:  # noqa: BLE001 — never raise into the poll cycle
            logger.exception("weather θ serving: reload failed; holding")
            self._resolution = Resolution(
                Mode.HOLD, "reload_failed", f"reload failed: {type(exc).__name__}: {exc}"
            )
        self._write_capability()

    def _status_of(self, model_id: str) -> str:
        try:
            row = self._registry.get(model_id) if self._registry is not None else None
        except Exception:  # noqa: BLE001 — a status for a log line only
            return "status unreadable"
        return f"now {row.status}" if row is not None else "row gone"

    @property
    def serving(self) -> bool:
        """True while a θ is served (THETA mode): the cycle then needs ``fed``."""
        return self._resolution.mode is Mode.THETA and self._resolution.theta is not None

    def begin_cycle(
        self,
        contract_ids: Iterable[str],
        *,
        generation: Any = None,
        now: datetime | None = None,
        fed: Iterable[str] | None = None,
    ) -> None:
        """The cycle's legs, grouped by event, after the price-feed update. Nothing is
        predicted here: each event's ladder is computed at its first ``serve``.

        ``fed`` is the set of legs the poll loop will hand the strategy this cycle (its
        market data read and valid). A sibling outside it is never predicted, and is in
        the rest cell: predicting it would write an incumbent cell the loop never writes,
        and so change what the weather_baseline cohort records (the incumbent's own
        measurement must not depend on whether θ is served). ``None``: every leg."""
        self._cycle = None
        self.codes.clear()
        theta = self._resolution.theta
        if self._resolution.mode is not Mode.THETA or theta is None:
            return
        try:
            legs: dict[str, list[str]] = {}
            event_of: dict[str, str] = {}
            for cid in dict.fromkeys(contract_ids):
                key = _event_key(cid)
                if key is None:
                    continue
                legs.setdefault(key, []).append(cid)
                event_of[cid] = key
            self._cycle = _Cycle(
                theta=theta,
                now=now or self._clock(),
                generation=generation,
                legs=legs,
                event_of=event_of,
                fed=None if fed is None else frozenset(fed),
            )
        except Exception:  # noqa: BLE001 — no cycle: every leg holds (serve: no_cycle)
            logger.exception("weather θ serving: begin_cycle failed; holding this cycle")

    # ── per leg ─────────────────────────────────────────────────────────────────────

    def serve(self, contract_id: str, prediction: Any) -> Served | None:
        """What directional prices ``contract_id`` with, given the incumbent's
        ``prediction``. None in INCUMBENT mode: the unchanged path."""
        res = self._resolution
        if res.mode is Mode.INCUMBENT or not _is_weather(contract_id):
            return None
        served = self._serve(contract_id, prediction, res)
        self.codes[served.code] += 1
        return served

    def _serve(self, contract_id: str, prediction: Any, res: Resolution) -> Served:
        def held(code: str) -> Served:
            return Served(prediction, False, code)

        if res.mode is not Mode.THETA or res.theta is None:
            return held(res.code)
        cycle = self._cycle
        if cycle is None or cycle.theta != res.theta:
            return held("no_cycle")
        try:
            key = cycle.event_of.get(contract_id)
            if key is None:
                return held("not_in_cycle")
            memo_key = (key, cycle.generation)
            ladder = cycle.ladders.get(memo_key)
            if ladder is None:
                ladder = self._event_ladder(cycle, key, contract_id, prediction)
                cycle.ladders[memo_key] = ladder
            if isinstance(ladder, str):
                return held(ladder)
            # The DECISION time, not only the cycle's start: a leg evaluated after the
            # cutoff (a long cycle, a streamed update) takes no new entry either.
            if self._clock() >= ladder.cutoff:
                return held("after_forecast_cutoff")
            cell = ladder.cells.get(contract_id)
            if cell is None:
                return held("unquoted_leg")
            theta_p, p_inc = cell
            return Served(
                _theta_prediction(prediction, theta_p, p_inc, cycle.theta), True, "served"
            )
        except Exception:  # noqa: BLE001 — a fault on one leg holds that leg
            logger.exception("weather θ serving: serve failed for %s; held", contract_id)
            return held("serve_failed")

    def _event_ladder(
        self, cycle: _Cycle, key: str, contract_id: str, prediction: Any
    ) -> _Ladder | str:
        """θ's P(YES) for every priced leg of one event, or the code it is not served."""
        from sibyl.domains.weather.baseline_observations import is_recordable_touch
        from sibyl.research import weather_fitness as wf
        from sibyl.research import weather_predictor as wp

        parsed = wf._parse_event_key(key)
        if parsed is None:
            return "unvalidated_event"
        cutoff = wf.forecast_cutoff_utc(*parsed)
        if cutoff is None:
            return "no_station_timezone"
        if cycle.now >= cutoff:
            return "after_forecast_cutoff"
        legs = cycle.legs.get(key, [])
        if len({wf._kalshi_event(c) for c in legs}) != 1:
            return "event_spans_venue_events"
        if self._quote is None or self._predict is None:
            return "not_bound"
        priced: list[str] = []
        probs: list[float] = []
        mids: list[float | None] = []
        unpriced = False
        for cid in legs:
            if cid != contract_id and cycle.fed is not None and cid not in cycle.fed:
                # The loop never predicts this leg this cycle: neither does θ (above).
                unpriced = True
                continue
            quote = self._quote(cid)
            if quote is None or not is_recordable_touch(quote):
                unpriced = True
                continue
            pred = prediction if cid == contract_id else self._predict(cid)
            p = _probability(pred)
            mid = wf._yes_mid(quote.bid, quote.ask)
            if p is None or mid is None:
                unpriced = True
                continue
            priced.append(cid)
            probs.append(p)
            mids.append(mid)
        if not priced:
            return "no_priced_leg"
        cells = [wp.Cell(p, m, False) for p, m in zip(probs, mids, strict=True)]
        if wf.has_rest_cell(probs, unpriced=unpriced):
            p_rest, market_rest = wf.rest_cell_mass(probs, mids)
            cells.append(wp.Cell(p_rest, market_rest, True))
        try:
            out = wp.predict_event(cycle.theta.predictor, cells)
        except (wp.PredictorOutputError, wp.PredictorError) as exc:
            logger.warning("weather θ serving: %s not transformable: %s", key, exc)
            return "predictor_output"
        return _Ladder(
            cells={cid: (out[i], probs[i]) for i, cid in enumerate(priced)}, cutoff=cutoff
        )

    # ── resting orders ──────────────────────────────────────────────────────────────

    def sweep_gate(self) -> dict[str, Any]:
        """The executor sweep's two gates: ``entry_allowed`` (may a stale order be
        REQUOTED?) and ``must_cancel`` (must a resting order be CANCELLED now?)."""
        return {"entry_allowed": self.entry_allowed, "must_cancel": self.must_cancel}

    def entry_allowed(self, signal: Any) -> bool:
        """Whether an order from ``signal`` may be placed AGAIN now: the requote gate of the
        executor's maker sweep (B1). A requote is a new order, so it is judged as a new
        entry is: by the serving state of THIS cycle and the decision time.

        Always True for an exit (risk-reducing), for a contract outside weather, and in
        INCUMBENT mode (the unchanged path). Otherwise a weather order is requoted only
        when it is the served θ's own entry and its event's forecast cutoff has not
        passed: on a HOLD, a θ swap, an unstamped order under θ, or past the cutoff it is
        never requoted. A fault answers False (fail closed: no new order). Whether a
        RESTING order is cancelled is :meth:`must_cancel`'s, a narrower question."""
        from sibyl.trading.signal import EXIT_METADATA_KEYS

        meta = getattr(signal, "metadata", None)
        if isinstance(meta, Mapping) and any(meta.get(k) for k in EXIT_METADATA_KEYS):
            return True  # outside the try: an exit is never refused, even on a fault below
        try:
            contract_id = str(getattr(signal, "contract_id", ""))
            res = self._resolution
            if res.mode is Mode.INCUMBENT or not _is_weather(contract_id):
                return True
            if res.mode is not Mode.THETA or res.theta is None:
                return False
            stamp = theta_stamp(getattr(signal, "metadata", None))
            if stamp is None or any(
                stamp.get(k) != v for k, v in res.theta.stamp().items() if k != "model_dir"
            ):
                return False
            cutoff = _event_cutoff(contract_id)
            return cutoff is not None and self._clock() < cutoff
        except Exception:  # noqa: BLE001 — an entry that cannot be judged does not stand
            logger.warning("weather θ serving: cannot judge an order; no requote", exc_info=True)
            return False

    def must_cancel(self, signal: Any) -> bool:
        """Whether a RESTING order from ``signal`` must be cancelled now (``cancel_refused``,
        at the top of the cycle, before each leg's price sync, and in the sweep).

        Only a POSITIVELY identified θ entry is ever cancelled: a ``theta_served`` stamp
        and no exit tag, that :meth:`entry_allowed` no longer allows (a HOLD, another θ
        served, the event's cutoff passed). An order whose nature is unknown (no exit tag
        and no θ stamp, e.g. one restored from a checkpoint with no metadata, which may be
        an EXIT) is never cancelled here: cancelling a resting exit would leave the
        position open, so the unknown case fails safe toward keeping it. Exits stand."""
        from sibyl.trading.signal import EXIT_METADATA_KEYS

        meta = getattr(signal, "metadata", None)
        if not isinstance(meta, Mapping) or any(meta.get(k) for k in EXIT_METADATA_KEYS):
            return False
        if theta_stamp(meta) is None:
            return False  # not positively a θ entry: never cancelled here
        return not self.entry_allowed(signal)

    # ── the S3c capability file ─────────────────────────────────────────────────────

    def capability(self) -> dict[str, Any]:
        res = self._resolution
        return {
            "schema": CAPABILITY_SCHEMA,
            "domain": DOMAIN,
            "tier": SERVED_TIER,
            "mode": res.mode.value,
            "code": res.code,
            "reason": res.reason,
            "served": res.theta.stamp() if res.theta is not None else None,
            "incumbent": _parent_model_id(),
            "updated_at": self._clock().isoformat(),
            "pid": os.getpid(),
            "code_sha": os.environ.get("SIBYL_BUILD_SHA"),
            "last_cycle": dict(sorted(self.codes.items())),
        }

    def _write_capability(self) -> None:
        path = self._capability_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self.capability(), indent=2, sort_keys=True) + "\n")
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001 — a capability write never stops the book
            logger.warning("weather θ serving: capability file %s not written", path, exc_info=True)


def _event_cutoff(contract_id: str) -> datetime | None:
    """The forecast cutoff (UTC) of ``contract_id``'s DAILY_HIGH event, or None."""
    from sibyl.research import weather_fitness as wf

    key = _event_key(contract_id)
    parsed = wf._parse_event_key(key) if key is not None else None
    return wf.forecast_cutoff_utc(*parsed) if parsed is not None else None


def _parent_model_id() -> str:
    from sibyl.research.weather_predictor import PARENT_MODEL_ID

    return PARENT_MODEL_ID


def _probability(prediction: Any) -> float | None:
    """The incumbent's P(YES) in a prediction, or None (no usable cell)."""
    if prediction is None:
        return None
    p = getattr(prediction, "probability", None)
    if isinstance(p, bool) or not isinstance(p, int | float):
        return None
    p = float(p)
    return p if math.isfinite(p) and 0.0 <= p <= 1.0 else None


def _theta_prediction(prediction: Any, theta_p: float, p_inc: float, theta: ServedTheta) -> Any:
    """The incumbent's prediction with θ's P(YES), θ's attestation, and the stamp. A
    copy: the incumbent's cached output (and the model's memo) are never written."""
    from sibyl.learning.prob_convention import YES_PROB_ATTESTED_BY_KEY

    output = dict(getattr(prediction, "full_output", None) or {})
    output["probability"] = theta_p
    output[YES_PROB_ATTESTED_BY_KEY] = SERVING_ATTESTATION
    output[THETA_SERVED_KEY] = {**theta.stamp(), "incumbent_p_yes": p_inc}
    return replace(prediction, probability=theta_p, full_output=output)


def read_capability(path: Path | str | None = None) -> dict[str, Any] | str:
    """The capability file's content, or why it cannot be read."""
    target = Path(path) if path is not None else DEFAULT_CAPABILITY_PATH
    try:
        data = json.loads(target.read_text())
    except FileNotFoundError:
        return f"no serving capability file at {target}"
    except Exception as exc:  # noqa: BLE001 — unreadable is a reason, never a crash
        return f"serving capability file {target} unreadable: {type(exc).__name__}: {exc}"
    if not isinstance(data, dict) or data.get("schema") != CAPABILITY_SCHEMA:
        return f"serving capability file {target} is not schema {CAPABILITY_SCHEMA}"
    return data


def served_matches(
    capability: dict[str, Any] | str, theta: Any, *, now: datetime
) -> tuple[bool | None, str]:
    """``(served, note)``: True only when a FRESH capability file says the book serves
    exactly ``theta`` (model_id, version, and the digest its registry row carries). None
    when there is no file to read; False for anything else, with why."""
    if isinstance(capability, str):
        return (None if capability.startswith("no serving capability file") else False), capability
    try:
        updated = datetime.fromisoformat(str(capability.get("updated_at")))
    except ValueError:
        return False, f"capability updated_at {capability.get('updated_at')!r} is unreadable"
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    age = now - updated
    if age < -timedelta(minutes=5):
        return False, f"capability updated_at {updated.isoformat()} is in the future"
    if age > CAPABILITY_MAX_AGE:
        return False, f"capability file is stale ({age} old, the limit is {CAPABILITY_MAX_AGE})"
    if capability.get("mode") != Mode.THETA.value:
        return False, (
            f"the book serves {capability.get('mode')!r} ({capability.get('code')}): "
            f"{capability.get('reason')}"
        )
    served = capability.get("served") or {}
    want = {
        "model_id": theta.model_id,
        "model_version": int(theta.version),
        "predictor_digest": (theta.metrics or {}).get("config_hash"),
    }
    got = {k: served.get(k) for k in want}
    if got != want:
        return False, f"the book serves {got}, not the paper_active θ {want}"
    return (
        True,
        f"the book serves {theta.model_id} v{theta.version} (updated {updated.isoformat()})",
    )


__all__ = [
    "CAPABILITY_MAX_AGE",
    "CONFIG_KEY",
    "DEFAULT_CAPABILITY_PATH",
    "SERVING_ATTESTATION",
    "THETA_SERVED_KEY",
    "Mode",
    "Resolution",
    "Served",
    "ServedTheta",
    "ThetaServer",
    "read_capability",
    "resolve_served_theta",
    "served_matches",
    "served_model_id",
    "theta_stamp",
]
