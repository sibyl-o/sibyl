"""Validator decision → settlement outcome ledger (SSL substrate).

Pipes ``ClaudeSignalValidator`` decisions through to a labelled
``(decision, suggested_qty, actual_outcome, realized_pnl)`` row whenever
the underlying contract settles. Two flat JSONL files:

* ``data/validator_decisions.jsonl`` — one row per call to
  ``ClaudeSignalValidator.validate``. Keyed by ``contract_id`` for the
  later join.
* ``data/validator_outcomes.jsonl`` — appended when a settlement arrives
  for a contract that has at least one prior validator decision.
  Each row joins the validator decision with the realized P&L.

The outcome rows are the SSL training data: did APPROVE win? Did REJECT
correctly avoid losers? Did REDUCE land between the two? Daily Claude
digest reads this, computes per-decision win rate / avg P&L, and either
adjusts the validator's system prompt or auto-disables the validator if
its track record is worse than passthrough.

Usage:

.. code-block:: python

    from sibyl.trading.validator_outcome_ledger import (
        record_decision,
        ValidatorOutcomeRecorder,
    )

    # In the validator path:
    result = validator.validate(signal)
    record_decision(signal, result)  # idempotent on (timestamp, contract_id)

    # In the trader's startup wiring:
    recorder = ValidatorOutcomeRecorder()
    settlement_bus.subscribe(recorder)  # on_settlement → join + write outcome row
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.learning.settlement_bus import SettlementEvent
    from sibyl.trading.claude_signal_validator import ClaudeValidationResult
    from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)

DEFAULT_DECISIONS_PATH = "data/validator_decisions.jsonl"
DEFAULT_OUTCOMES_PATH = "data/validator_outcomes.jsonl"


def normalize_side(side: Any) -> str | None:
    """Normalize a side value (Side enum / "yes" / "Side.NO" / ...) to "yes"/"no".

    Returns None for non-binary or unknown sides (buy/sell/empty) — callers must
    fail closed (no YES-prob conversion) rather than guess a convention.
    """
    s = str(getattr(side, "value", side) or "").lower()
    if s in ("yes", "side.yes"):
        return "yes"
    if s in ("no", "side.no"):
        return "no"
    return None


def compute_yes_prob(
    model_prob: Any,
    side: Any,
    forecast_prob: Any = None,
) -> float | None:
    """The calibrated P(YES) for a binary-contract prediction (ADR-021 #24).

    ``signal.model_prob`` is SIDE-RELATIVE — the traded-side bet-confidence
    after directional.py's NO-side flip (and the ensemble's blend of flipped
    children). Scoring it against ``actual_outcome_yes`` corrupts Brier/IC for
    every side='no' row. The honest P(YES) is:

    1. the stamped ``metadata["forecast_prob"]`` when present (the pre-flip
       calibrated forecast, stamped at emit time by directional.py and
       SignalEnsembleStrategy), else
    2. the side-converted model_prob (``1 - p`` for side='no', ``p`` for
       side='yes'), else
    3. None — an unknown/non-binary side cannot prove a convention, so the
       row is not YES-prob scoreable (fail-closed, never guessed).
    """
    if isinstance(forecast_prob, (int, float)) and not isinstance(forecast_prob, bool):
        return float(forecast_prob)
    if isinstance(model_prob, bool) or not isinstance(model_prob, (int, float)):
        return None
    side_norm = normalize_side(side)
    if side_norm == "no":
        return 1.0 - float(model_prob)
    if side_norm == "yes":
        return float(model_prob)
    return None


def record_decision(
    signal: Signal,
    result: ClaudeValidationResult,
    *,
    decisions_path: str | Path = DEFAULT_DECISIONS_PATH,
) -> None:
    """Append a validator-decision row to the JSONL ledger.

    Schema (one JSON object per line)::

        {
          "timestamp":          ISO-8601 UTC,
          "contract_id":        "KXBTC-...",
          "decision":           "approve" | "reduce" | "reject",
          "confidence":         float,
          "reasoning":          str,
          "suggested_quantity": int | null,
          "from_cache":         bool,
          "api_latency_ms":     float,
          "signal": {           # snapshot for offline join
              "side":           "yes" | "no",
              "quantity":       int,
              "price_cents":    int,
              "edge_cents":     int,
              "model_prob":     float,
              "confidence":     float,
              "strategy":       str
          }
        }

    Idempotent at (timestamp, contract_id) — writing the same decision
    twice in the same wall-clock microsecond would dedup, but in practice
    the timestamp is generated fresh per call so re-runs always append.
    """
    path = Path(decisions_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    row = {
        "timestamp": datetime.now(UTC).isoformat(),
        "contract_id": signal.contract_id,
        "decision": str(result.decision),
        "confidence": float(result.confidence),
        "reasoning": result.reasoning,
        "suggested_quantity": result.suggested_quantity,
        "from_cache": result.from_cache,
        "api_latency_ms": result.api_latency_ms,
        "signal": _signal_snapshot(signal),
    }
    with path.open("a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def _signal_snapshot(signal: Signal) -> dict[str, Any]:
    """Capture the join-relevant signal fields (no Side enum leak).

    ``model_id`` is sourced from ``signal.metadata`` — strategies that
    set ``metadata["model_id"]`` per prediction give the tournament's
    per-challenger inference filter (plan item #2) something to scope
    against. Absent on legacy strategies; in that case the snapshot's
    ``model_id`` stays None and the outcome row's top-level
    ``model_id`` is None too, so the all-outcomes baseline still
    consumes the row but model-id-filtered challengers don't.
    """
    metadata = getattr(signal, "metadata", None) or {}
    raw_model_id = metadata.get("model_id")
    snapshot: dict[str, Any] = {
        "side": str(signal.side),
        "quantity": int(getattr(signal, "quantity", 0)),
        "price_cents": int(getattr(signal, "price_cents", 0)),
        "edge_cents": int(getattr(signal, "edge_cents", 0)),
        "model_prob": float(getattr(signal, "model_prob", 0.0)),
        "confidence": float(getattr(signal, "confidence", 0.0)),
        "strategy": str(getattr(signal, "strategy", "")),
        "model_id": str(raw_model_id) if raw_model_id is not None else None,
    }
    # ADR-021 #24 (YES-prob coherence): persist the calibrated P(YES) alongside
    # the side-relative model_prob so downstream scorers never have to guess the
    # convention. Stamped forecast_prob wins; else side-converted model_prob.
    yes_prob = compute_yes_prob(snapshot["model_prob"], signal.side, metadata.get("forecast_prob"))
    if yes_prob is not None:
        snapshot["yes_prob"] = yes_prob
    # Pre-rolling (static-calibrated) prob, present only when the crypto rolling
    # recalibrator was APPLIED. Persisting it lets the rolling-calibrator refit
    # bucket on the static prob instead of its own (emitted) output — loop-safe.
    pre_rolling = metadata.get("calibrated_prob")
    if isinstance(pre_rolling, (int, float)) and not isinstance(pre_rolling, bool):
        snapshot["calibrated_prob"] = float(pre_rolling)
    # Rolling-recal shadow value (what the rolling layer WOULD emit) + whether it was
    # applied. Persisting both makes a forward shadow comparison — rolling_adjusted_prob
    # vs the emitted signal_predicted_prob vs the settled outcome — measurable from the
    # ledger. Present only on crypto v17 cohort rows that carry a rolling sidecar.
    rolling_adj = metadata.get("rolling_adjusted_prob")
    if isinstance(rolling_adj, (int, float)) and not isinstance(rolling_adj, bool):
        snapshot["rolling_adjusted_prob"] = float(rolling_adj)
    applied = metadata.get("rolling_recal_applied")
    if isinstance(applied, bool):
        snapshot["rolling_recal_applied"] = applied
    return snapshot


class ValidatorOutcomeRecorder:
    """Settlement subscriber that joins decisions → outcomes.

    Constructed at trader startup, attached to the
    :class:`sibyl.learning.settlement_bus.SettlementBus`. On every
    settlement, scans the decisions ledger for matching ``contract_id``
    rows and writes an outcome row per match.

    The contract_id → decisions index is rebuilt lazily on first use and
    refreshed when the file mtime changes. For the live volume (a few
    hundred decisions/day) this is cheap; switch to a SQLite index if
    we ever cross 10⁵ decisions.
    """

    def __init__(
        self,
        *,
        decisions_path: str | Path = DEFAULT_DECISIONS_PATH,
        outcomes_path: str | Path = DEFAULT_OUTCOMES_PATH,
    ) -> None:
        self._decisions_path = Path(decisions_path)
        self._outcomes_path = Path(outcomes_path)
        self._index: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._index_stat: tuple[float, int] | None = None

    def on_settlement(self, event: SettlementEvent) -> None:
        """Settlement bus contract: join + write outcome rows."""
        self._refresh_index_if_stale()
        decisions = self._index.get(event.contract_id) or []
        if not decisions:
            return

        self._outcomes_path.parent.mkdir(parents=True, exist_ok=True)
        with self._outcomes_path.open("a") as fh:
            for decision in decisions:
                row = self._build_outcome_row(decision, event)
                fh.write(json.dumps(row, default=str) + "\n")

    def _refresh_index_if_stale(self) -> None:
        # Watch (mtime, size). mtime alone misses appends that happen within
        # the filesystem's mtime resolution (sub-second on ext4) — size catches
        # those because every record_decision adds bytes.
        if not self._decisions_path.exists():
            self._index = defaultdict(list)
            self._index_stat = None
            return
        st = self._decisions_path.stat()
        cur = (st.st_mtime, st.st_size)
        if self._index_stat == cur:
            return
        new_index: dict[str, list[dict[str, Any]]] = defaultdict(list)
        with self._decisions_path.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cid = row.get("contract_id")
                if cid:
                    new_index[cid].append(row)
        self._index = new_index
        self._index_stat = cur

    @staticmethod
    def _build_outcome_row(
        decision: dict[str, Any],
        event: SettlementEvent,
    ) -> dict[str, Any]:
        signal = decision.get("signal") or {}
        side = signal.get("side", "yes").lower()
        # Outcome was correct iff (side=yes AND outcome_yes) or (side=no AND not outcome_yes).
        outcome_correct = (side in ("yes", "side.yes") and event.outcome) or (
            side in ("no", "side.no") and not event.outcome
        )
        row = {
            "decided_at": decision.get("timestamp"),
            "settled_at": event.settled_at.isoformat()
            if hasattr(event.settled_at, "isoformat")
            else str(event.settled_at),
            "contract_id": event.contract_id,
            "domain": event.domain,
            # Top-level model_id so tournament scorers can scope rows
            # to one challenger's predictions cheaply (plan item #2).
            # Sourced from the signal snapshot; None for legacy
            # strategies that don't populate metadata["model_id"].
            "model_id": signal.get("model_id"),
            "decision": decision.get("decision"),
            "decision_confidence": decision.get("confidence"),
            "decision_reasoning": decision.get("reasoning"),
            "suggested_quantity": decision.get("suggested_quantity"),
            "signal_quantity": signal.get("quantity"),
            "signal_predicted_prob": signal.get("model_prob"),
            # ADR-021 #24 (YES-prob coherence, forward-only): the traded side and
            # the calibrated P(YES). ``signal_predicted_prob`` above is SIDE-
            # RELATIVE (P of the bet side) — scoring it against
            # ``actual_outcome_yes`` corrupted crypto Brier on every side='no'
            # row. Scorers (score_round_for_binary_challenger,
            # _crypto_paired_comparison) read ``yes_prob`` and EXCLUDE rows
            # without it; the file is never rewritten (legacy rows stay as-is).
            # The snapshot's own yes_prob wins (stamped forecast_prob at emit
            # time); a pre-fix decision snapshot falls back to side-conversion,
            # which is honest because the snapshot's side is authoritative.
            "side": normalize_side(side),
            "actual_outcome_yes": bool(event.outcome),
            "outcome_correct": outcome_correct,
            "realized_pnl_cents": int(event.realized_pnl_cents),
            "from_cache": decision.get("from_cache", False),
        }
        yes_prob = signal.get("yes_prob")
        if isinstance(yes_prob, bool) or not isinstance(yes_prob, (int, float)):
            yes_prob = compute_yes_prob(signal.get("model_prob"), side)
        if yes_prob is not None:
            row["yes_prob"] = float(yes_prob)
        # Carry the rolling-recal shadow + loop-safety fields through to the OUTCOME
        # row (flattened) so validator_outcomes is self-sufficient for (a) forward
        # shadow validation (rolling_adjusted_prob vs signal_predicted_prob vs outcome)
        # and (b) loop-safe refit (build_rolling_calibrator prefers calibrated_prob).
        # Present only on crypto cohort rows; copied verbatim from the decision snapshot.
        for key in ("calibrated_prob", "rolling_adjusted_prob", "rolling_recal_applied"):
            if key in signal:
                row[key] = signal[key]
        return row


def _parse_ledger_ts(value: Any) -> datetime | None:
    """Parse a ledger timestamp field; naive values are assumed UTC."""
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


def load_outcomes(
    path: str | Path = DEFAULT_OUTCOMES_PATH,
    *,
    domain: str | None = None,
    settled_since: datetime | None = None,
    settled_until: datetime | None = None,
) -> list[dict[str, Any]]:
    """Load outcome rows from the ledger; returns [] if missing.

    With no filters this is the legacy full read (every row — kept for callers
    that genuinely need the whole ledger, e.g. the CLI summary). When ``domain``
    / ``settled_since`` / ``settled_until`` are given, rows are filtered DURING
    the line-by-line parse and non-matching rows are discarded immediately, so a
    bounded read (gate fold window, live-trial OOS window, dashboard panel) never
    materializes the full ~10^5-row ledger into memory.

    Fail-closed on the time filter: a row whose ``settled_at`` is missing or
    unparseable cannot prove it is inside the requested window, so it is EXCLUDED
    whenever ``settled_since``/``settled_until`` is active (never fabricated into
    a measurement window).
    """
    p = Path(path)
    if not p.exists():
        return []
    since = settled_since if settled_since is None else _coerce_utc(settled_since)
    until = settled_until if settled_until is None else _coerce_utc(settled_until)
    rows: list[dict[str, Any]] = []
    with p.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning("Skipping malformed outcome row: %s", exc)
                continue
            if domain is not None and (row.get("domain") or "") != domain:
                continue
            if since is not None or until is not None:
                settled_ts = _parse_ledger_ts(row.get("settled_at"))
                if settled_ts is None:
                    continue  # cannot prove in-window → excluded (fail-closed)
                if since is not None and settled_ts < since:
                    continue
                if until is not None and settled_ts > until:
                    continue
            rows.append(row)
    return rows


def _coerce_utc(ts: datetime) -> datetime:
    """Treat a naive bound as UTC (the ledger writes UTC ISO timestamps)."""
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


def summarize(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Aggregate outcome rows by decision → win/loss + realized P&L stats.

    Returns a dict keyed by decision string with::

        {
          "n":                    int,
          "correct":              int,
          "incorrect":            int,
          "win_rate":             float in [0, 1],
          "total_pnl_cents":      int,
          "mean_pnl_cents":       float,
          "from_cache_pct":       float in [0, 1]
        }

    Use this as the input to a daily Claude digest: "REJECT correctly
    avoided $X over the last week; APPROVE bled $Y on rejected-by-cache
    duplicates", etc.
    """
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        decision = row.get("decision", "unknown")
        bucket = out.setdefault(
            decision,
            {
                "n": 0,
                "correct": 0,
                "incorrect": 0,
                "_pnl_sum": 0,
                "_cached": 0,
            },
        )
        bucket["n"] += 1
        if row.get("outcome_correct"):
            bucket["correct"] += 1
        else:
            bucket["incorrect"] += 1
        bucket["_pnl_sum"] += int(row.get("realized_pnl_cents", 0))
        if row.get("from_cache"):
            bucket["_cached"] += 1
    for bucket in out.values():
        n = max(1, bucket["n"])
        bucket["win_rate"] = bucket["correct"] / n
        bucket["total_pnl_cents"] = bucket.pop("_pnl_sum")
        bucket["mean_pnl_cents"] = bucket["total_pnl_cents"] / n
        bucket["from_cache_pct"] = bucket.pop("_cached") / n
    return out


def result_to_dict(result: ClaudeValidationResult) -> dict[str, Any]:
    """Render a validator result to a flat dict (for tests / digests)."""
    d = asdict(result)
    d["decision"] = str(result.decision)
    return d
