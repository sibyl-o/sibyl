"""Project in-process binary settlements into ``validator_outcomes.jsonl``.

The 5 binary Kalshi domains (nfl, mlb, nhl, weather, economics) settle their
paper positions inside ``LiveTrader`` and append a row per settlement to
``logs/trading/settlements.jsonl`` (``live_trader.py`` ~line 2681). That row
already carries everything the tournament's Brier-skill scorer needs —
``domain``, ``predicted_prob`` (SIDE-RELATIVE — the traded-side bet-confidence,
NOT P(YES); ADR-021 #24), ``yes_prob`` (the calibrated P(YES) the scorer
actually reads), ``outcome_yes`` (the market's realized YES outcome), ``side``,
``contract_id``, ``timestamp`` — with ONE exception: ``model_id``.

But ``research.tournament.score_round_for_binary_challenger`` reads
``data/validator_outcomes.jsonl``, NOT ``settlements.jsonl``. The only general
producer of that file is ``LiveTrader._write_validator_outcome_row``, which
silently skips every settlement when ``[tournament] model_id`` is unset (it is,
for all 5 binary-domain paper configs). Net effect: these domains accumulate
real settlements but write ZERO outcome rows, so every weekly tournament round
is DEGEN (``ic=None, n_obs=0``) and nothing ever scores.

This module is the per-domain settlement poller (the proven pattern — it mirrors
``scripts/settle_crypto_cohort_outcomes.py`` for crypto, but the outcome source
here is the already-settled ``settlements.jsonl`` rather than a price-at-expiry
recompute). It projects each settlement for a domain into a correctly-keyed
``validator_outcomes.jsonl`` row, idempotently (a settled-key checkpoint), so
the existing scorer consumes them with no scorer change.

Single producer by design: it is the poller (NOT the inline bridge) that fuels
the binary tournaments, so the two never double-write the same settlement. Run
it per domain from a timer (``sibyl-settle-outcomes@<domain>.timer``) ahead of
the weekly ``sibyl-tournament-round@<domain>`` round.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_SETTLEMENTS_PATH = "logs/trading/settlements.jsonl"
DEFAULT_OUTCOMES_PATH = "data/validator_outcomes.jsonl"

#: Domains whose binary settlements this poller projects. Crypto is excluded —
#: it has its own dedicated price-at-expiry settler
#: (``scripts/settle_crypto_cohort_outcomes.py``); double-projecting its
#: in-process settlements here would double-count its Brier observations.
BINARY_DOMAINS: frozenset[str] = frozenset({"nfl", "mlb", "nhl", "weather", "economics"})

#: Soft per-domain default for the outcome row's ``model_id`` when the
#: settlement row carries none. The baseline tournament challenger scores with
#: ``model_id_filter=None`` (consumes all of a domain's rows regardless of this
#: value), so this default only matters to future per-model challengers — but a
#: meaningful tag beats an empty string. Override with ``model_id=`` / ``--model-id``.
_PRODUCTION_MODEL_ID: dict[str, str] = {
    "nfl": "nfl_v3",
    "mlb": "mlb_v2",
    "nhl": "nhl_v1",
    "weather": "weather_v2",
    "economics": "economics_bayesian_v3",
}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _looks_like_timestamp(s: str) -> bool:
    """True if ``s`` parses as an ISO-8601 datetime (the legacy key prefix)."""
    try:
        datetime.fromisoformat(s)
        return True
    except ValueError:
        return False


def _normalize_key(key: str) -> str:
    """Reduce a checkpoint key to the contract-grained form.

    Legacy checkpoints stored ``"<timestamp>|<contract_id>"`` keys (the old
    ``_settlement_key`` grain). The contract-grained key is just the
    contract_id, so a restart re-settlement — which carries a DIFFERENT
    timestamp but the SAME contract — collapses to one outcome row instead of
    N (the 11x economics duplication, flywheel audit #4). Normalizing on load
    makes the new grain backward-compatible: legacy ``ts|cid`` entries map to
    ``cid`` so already-projected contracts are NOT re-projected on changeover.

    Splits on the FIRST ``|`` and strips the prefix only when it parses as a
    timestamp — so a contract_id that itself contains ``|`` (none today, but
    defensive: a naive ``rsplit('|', 1)[-1]`` would silently truncate it and
    alias two distinct contracts to the same key).
    """
    head, sep, tail = key.partition("|")
    if sep and _looks_like_timestamp(head):
        return tail
    return key


def _load_checkpoint(path: Path) -> set[str]:
    """Load the set of already-projected settlement keys (idempotency).

    Keys are normalized to the contract-grained form so a checkpoint written
    under the legacy ``ts|cid`` grain still dedups correctly.
    """
    if not path.exists():
        return set()
    try:
        raw = json.loads(path.read_text()).get("projected", [])
    except (json.JSONDecodeError, OSError):
        logger.warning("Corrupt checkpoint %s — starting fresh", path)
        return set()
    return {_normalize_key(str(k)) for k in raw}


def _save_checkpoint(path: Path, projected: set[str]) -> None:
    """Atomic tmp+rename write (mirrors TournamentState.save / crypto settler)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".cktmp")
    with os.fdopen(fd, "w") as fh:
        json.dump({"projected": sorted(projected), "updated_at": _now_iso()}, fh, indent=2)
    os.replace(tmp, path)


def _settlement_key(row: dict[str, Any]) -> str | None:
    """Stable idempotency key for one settlement row — the contract_id.

    Kalshi binary prediction-market contracts settle EXACTLY once (YES or NO),
    so a contract is the right idempotency grain. The old ``(timestamp,
    contract_id)`` grain treated each restart-driven re-settlement — same
    contract, fresh timestamp — as a new observation, projecting one economics
    contract ~11x and inflating the Brier sample with duplicates (flywheel
    audit #4). Contract-grained dedup collapses those to one row. Restatements
    don't occur for one-shot binaries (outcomes come from the venue result).
    """
    cid = row.get("contract_id")
    if not cid:
        return None
    return str(cid)


def _resolve_model_id(domain: str, row: dict[str, Any], explicit: str | None) -> str | None:
    """Outcome-row ``model_id``: explicit override > row's own > domain default."""
    if explicit:
        return explicit
    row_mid = row.get("model_id")
    if row_mid:
        return str(row_mid)
    return _PRODUCTION_MODEL_ID.get(domain)


def _build_outcome_row(domain: str, row: dict[str, Any], model_id: str | None) -> dict[str, Any]:
    """Project one ``settlements.jsonl`` row into a ``validator_outcomes.jsonl`` row.

    Mirrors ``trading.validator_outcome_ledger._build_outcome_row`` /
    ``LiveTrader._write_validator_outcome_row`` so
    ``score_round_for_binary_challenger`` consumes it unchanged. ``settled_at``
    is the settlement's own timestamp (NOT now) so the scorer's trailing-window
    math is honest about when each observation occurred.
    """
    from sibyl.trading.validator_outcome_ledger import compute_yes_prob, normalize_side

    ts = str(row.get("timestamp"))
    outcome_yes = bool(row.get("outcome_yes"))
    side = str(row.get("side", "") or "").lower()
    # Audit-only field (the Brier scorer ignores it): did our traded side win?
    outcome_correct = (("yes" in side) and outcome_yes) or (("no" in side) and not outcome_yes)
    qty = int(row.get("quantity", 0) or 0)
    out = {
        "decided_at": ts,
        "settled_at": ts,
        "contract_id": row.get("contract_id"),
        "domain": domain,
        "model_id": model_id,
        "decision": "approve",
        "decision_confidence": float(row.get("confidence", 0.0) or 0.0),
        "decision_reasoning": "auto:settlements_projection",
        "suggested_quantity": qty,
        "signal_quantity": qty,
        "signal_predicted_prob": row.get("predicted_prob"),
        # ADR-021 #24 (YES-prob coherence): predicted_prob is SIDE-RELATIVE (the
        # traded-side bet-confidence). The fail-closed Brier scorer reads
        # yes_prob only: the settlement row's own yes_prob (written by
        # LiveTrader from the stamped forecast_prob) wins; a pre-fix settlement
        # row falls back to side-conversion, honest because the settlement
        # row's side is authoritative.
        "side": normalize_side(side),
        "actual_outcome_yes": outcome_yes,
        "outcome_correct": outcome_correct,
        "realized_pnl_cents": int(row.get("realized_pnl_cents", 0) or 0),
        "from_cache": False,
    }
    yes_prob = row.get("yes_prob")
    if isinstance(yes_prob, bool) or not isinstance(yes_prob, (int, float)):
        yes_prob = compute_yes_prob(row.get("predicted_prob"), side)
    if yes_prob is not None:
        out["yes_prob"] = float(yes_prob)
    return out


def _iter_settlement_rows(settlements_path: Path) -> list[dict[str, Any]]:
    """Read every JSON object from ``settlements.jsonl`` AND its rotated siblings.

    Nightly rotation truncates the live file and moves history to
    ``settlements.jsonl.1`` / ``settlements.jsonl.1.gz`` etc. The projector ran
    only the live file, so any contract that settled before a rotation but
    wasn't projected yet was lost (e.g. MLB's 30 rows rotated into a .gz before
    the poller shipped — flywheel audit #4). Read the live file plus every
    rotated sibling (plain or gzip); contract-grained dedup makes overlap
    between siblings harmless.
    """
    import glob
    import gzip

    rows: list[dict[str, Any]] = []
    # Live file first, then any rotated siblings (settlements.jsonl.1,
    # settlements.jsonl.2.gz, …). Sorting is cosmetic — dedup is order-free.
    siblings = sorted(glob.glob(str(settlements_path) + ".*"))
    paths = [settlements_path, *(Path(p) for p in siblings)]
    for path in paths:
        if not path.is_file():
            continue
        try:
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt") as fh:  # type: ignore[operator]
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            logger.warning("Could not read settlements file %s", path, exc_info=True)
            continue
    return rows


def project_domain_settlements(
    *,
    domain: str,
    settlements_path: str | Path = DEFAULT_SETTLEMENTS_PATH,
    outcomes_path: str | Path = DEFAULT_OUTCOMES_PATH,
    checkpoint_path: str | Path | None = None,
    model_id: str | None = None,
) -> dict[str, int]:
    """Project a domain's new settlements into validator_outcomes. Returns counts.

    Idempotent: a settlement already in the checkpoint is skipped, so re-running
    (or a daily timer overlapping an in-process bridge that later starts writing)
    never double-counts. Only rows with a numeric ``predicted_prob`` AND a
    parseable settlement timestamp are written (the others can't be Brier-scored)
    — but EVERY seen settlement is checkpointed so it isn't retried forever.
    """
    settlements_path = Path(settlements_path)
    outcomes_path = Path(outcomes_path)
    if checkpoint_path is None:
        checkpoint_path = outcomes_path.parent / f"settlement_outcomes_ckpt_{domain}.json"
    checkpoint_path = Path(checkpoint_path)

    projected = _load_checkpoint(checkpoint_path)
    counts = {
        "domain_rows": 0,
        "already_projected": 0,
        "no_key": 0,
        "unscoreable": 0,
        "written": 0,
    }

    new_rows: list[dict[str, Any]] = []
    newly_seen: set[str] = set()
    for row in _iter_settlement_rows(settlements_path):
        if (row.get("domain") or "") != domain:
            continue
        counts["domain_rows"] += 1
        key = _settlement_key(row)
        if key is None:
            counts["no_key"] += 1
            continue
        if key in projected or key in newly_seen:
            counts["already_projected"] += 1
            continue
        newly_seen.add(key)  # checkpoint even if unscoreable, so we don't retry it
        mid = _resolve_model_id(domain, row, model_id)
        out = _build_outcome_row(domain, row, mid)
        # The Brier scorer needs a numeric predicted_prob + a parseable settled_at.
        prob = out["signal_predicted_prob"]
        if not isinstance(prob, int | float):
            counts["unscoreable"] += 1
            continue
        try:
            datetime.fromisoformat(str(out["settled_at"]))
        except ValueError:
            counts["unscoreable"] += 1
            continue
        new_rows.append(out)

    if new_rows:
        outcomes_path.parent.mkdir(parents=True, exist_ok=True)
        with outcomes_path.open("a") as fh:
            for out in new_rows:
                fh.write(json.dumps(out, default=str) + "\n")
        counts["written"] = len(new_rows)

    if newly_seen:
        _save_checkpoint(checkpoint_path, projected | newly_seen)

    return counts
