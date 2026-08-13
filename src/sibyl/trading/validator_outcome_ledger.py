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

    NO INDEX IS RETAINED, deliberately. This class previously held a
    ``contract_id -> list[parsed row]`` dict rebuilt from the whole file, with
    the docstring "for the live volume (a few hundred decisions/day) this is
    cheap; switch to a SQLite index if we ever cross 10^5 decisions." Nothing
    ever watched that number. On 2026-07-31 the decisions file was 2.34 GB /
    4,710,699 lines — 47x the stated threshold — and a gdb-injected gc census of
    the live crypto paper daemon found 4,710,699 dicts of the decision key-shape
    (98% of every dict in the process) holding it at 13 GB RSS. 2.34 GB of JSON
    expands ~5.6x once parsed into Python objects. It OOMed an unrelated DL
    retrain job that needed 24 GB.

    The index bought nothing: the access pattern is ONE ``contract_id`` per
    settlement, and settlements are a few per day. It cost 13 GB of resident
    memory to save roughly one CPU-second per day of parsing. Scanning on demand
    is O(matches) in memory and needs no invalidation logic at all — which also
    deletes the ``(mtime, size)`` staleness guard, a guard the writer breaks by
    construction on an append-only file.

    The scan is cheap because it prefilters on raw bytes: ``contract_id`` is a
    distinctive token, so lines that cannot match are rejected without being
    parsed, and only candidates pay ``json.loads``.
    """

    # Resurrects the tripwire the old docstring only *described*. A capacity
    # assumption with no gauge is how this became a 13 GB incident: the comment
    # named the exact threshold and nothing ever compared against it.
    _WARN_DECISIONS_BYTES = 512 * 1024 * 1024

    def __init__(
        self,
        *,
        decisions_path: str | Path = DEFAULT_DECISIONS_PATH,
        outcomes_path: str | Path = DEFAULT_OUTCOMES_PATH,
    ) -> None:
        self._decisions_path = Path(decisions_path)
        self._outcomes_path = Path(outcomes_path)
        self._warned_oversize = False

    def on_settlement(self, event: SettlementEvent) -> None:
        """Settlement bus contract: join + write outcome rows."""
        decisions = self._decisions_for(event.contract_id)
        if not decisions:
            return

        self._outcomes_path.parent.mkdir(parents=True, exist_ok=True)
        with self._outcomes_path.open("a") as fh:
            for decision in decisions:
                row = self._build_outcome_row(decision, event)
                fh.write(json.dumps(row, default=str) + "\n")

    def _decisions_for(self, contract_id: str) -> list[dict[str, Any]]:
        """Every decision row for ``contract_id``, in file order.

        Binary mode on purpose: the prefilter is a raw byte-substring test, and
        binary reads also sidestep newline translation and decode errors on a
        file several daemons append to concurrently.

        A line that fails to decode or parse is SKIPPED, not fatal — a torn
        write from a concurrent appender must not take down the settlement path.

        ARCHIVE FALLBACK (jsonl-rotation): the decisions file keeps a bounded
        live tail (14d / 96 MiB — ``jsonl_rotation.POLICIES``); older rows sit
        in gzip segments under ``data/archive/validator_decisions/``. A
        contract whose decisions predate the tail (long-dated books like
        KXNFLMVP settle months after the decision) would otherwise settle with
        no join, so when the LIVE scan finds nothing the archives are scanned
        too (oldest first, same prefilter). The fallback fires only for
        genuinely old contracts — the common case (fresh contract, hits in the
        live tail) never touches an archive. Deliberate boundary: a contract
        with decisions BOTH sides of the rotation cutoff joins only its live
        rows (the settlement produced hits, so archives are skipped); that can
        drop pre-cutoff duplicate rows of a still-deciding contract, never the
        settlement itself.
        """
        if not contract_id:
            return []

        self._warn_if_oversize()
        needle = contract_id.encode("utf-8", "ignore")
        if not needle:
            return []

        hits: list[dict[str, Any]] = []
        if self._decisions_path.exists():
            with self._decisions_path.open("rb") as fh:
                for raw in fh:
                    # Byte prefilter: rejects ~every line without parsing it.
                    # This is what makes a full scan affordable at large sizes.
                    if needle not in raw:
                        continue
                    try:
                        row = json.loads(raw)
                    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                        continue
                    # `needle in raw` also matches the id appearing in some
                    # other field, so re-check exactly.
                    if isinstance(row, dict) and row.get("contract_id") == contract_id:
                        hits.append(row)
        if hits:
            return hits

        # Live tail had nothing — the decisions (if any) rotated out. Streamed
        # gunzip scan, fail-soft per segment, off the common path.
        from sibyl.monitoring.jsonl_rotation import iter_archive_lines

        for raw in iter_archive_lines(self._decisions_path):
            if needle not in raw:
                continue
            try:
                row = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                continue
            if isinstance(row, dict) and row.get("contract_id") == contract_id:
                hits.append(row)
        return hits

    def _warn_if_oversize(self) -> None:
        """Log once when the decisions file passes the size we designed for."""
        if self._warned_oversize:
            return
        try:
            size = self._decisions_path.stat().st_size
        except OSError:
            return
        if size < self._WARN_DECISIONS_BYTES:
            return
        self._warned_oversize = True
        logger.warning(
            "validator decisions ledger is %.2f GB (%s); every settlement scans it "
            "end to end. Rotate or partition it before scan latency becomes a "
            "problem on the settlement path.",
            size / 1e9,
            self._decisions_path,
        )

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

    ARCHIVE-AWARE since the jsonl-rotation change: the live file holds a
    bounded tail (``sibyl-jsonl-rotate.timer``); rotated-out rows live in gzip
    segments under ``data/archive/validator_outcomes/``. This reader spans
    BOTH, so no caller's window silently shrank when rotation shipped — an
    unfiltered call still sees the full history, and a ``settled_since`` call
    skips whole segments proven older than the window (every row in a segment
    predates the segment's rotation instant).

    Fail-closed on the time filter: a row whose ``settled_at`` is missing or
    unparseable cannot prove it is inside the requested window, so it is EXCLUDED
    whenever ``settled_since``/``settled_until`` is active (never fabricated into
    a measurement window).
    """
    # Lazy import: keeps trading↔monitoring import edges out of module import time.
    from sibyl.monitoring.jsonl_rotation import archive_segments, iter_history_lines

    p = Path(path)
    since = settled_since if settled_since is None else _coerce_utc(settled_since)
    until = settled_until if settled_until is None else _coerce_utc(settled_until)
    if not p.exists() and not archive_segments(p):
        return []
    rows: list[dict[str, Any]] = []
    for raw in iter_history_lines(p, since=since):
        line = raw.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.warning("Skipping malformed outcome row: %s", exc)
            continue
        if not isinstance(row, dict):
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
