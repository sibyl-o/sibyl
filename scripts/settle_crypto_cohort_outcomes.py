"""Settle expired v17 crypto-cohort shadow decisions into validator_outcomes.

The cohort shadow daemon writes ``shadow_record`` decision rows to
``validator_decisions.jsonl`` tagged with each expert's ``model_id``, but it
has NO settlement source — its synthetic contracts never settle, so
``ValidatorOutcomeRecorder`` never produces the ``validator_outcomes.jsonl``
rows the tournament scorer reads. Result: the 5 cohort experts accumulate
decisions forever but score zero tournament rounds (ic=None).

This is the offline batch settler (ADR-005 §L3). For each distinct expired
cohort contract it computes the realized binary outcome from stored OHLCV
**as of the contract's expiry** (look-ahead-safe) and feeds a synthetic
``SettlementEvent`` to a reused ``ValidatorOutcomeRecorder`` — letting the
existing join+write path emit the correctly-keyed outcome rows. Idempotent
via a settled-contract checkpoint. Off the trading hot path; run from a timer.

Design + adversarial review: workflow wcfjme8ji (2026-06-01). The realized
spot MUST come from ``CryptoDataStore.load(..., end=expiry_dt)`` (last bar at
or before expiry) — NOT ``CryptoPriceService.get_prices(lookback_bars=1)``
which returns the latest bar and would leak post-expiry price into a
backdated settlement.

Usage::

    uv run python scripts/settle_crypto_cohort_outcomes.py \
        --data-dir data/crypto \
        --decisions-path data/validator_decisions.jsonl \
        --outcomes-path data/validator_outcomes.jsonl
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# Cohort decisions carry this strategy tag (cohort_shadow.py:171). Filtering on
# it ensures we never settle real production decisions that share the ledger.
COHORT_STRATEGY = "v17_cohort_shadow"
DEFAULT_INTERVAL = "1h"


def _load_checkpoint(path: Path) -> set[str]:
    """Load the set of already-settled contract_ids (idempotency)."""
    if not path.exists():
        return set()
    try:
        return set(json.loads(path.read_text()).get("settled", []))
    except (json.JSONDecodeError, OSError):
        logger.warning("Corrupt checkpoint %s — starting fresh", path)
        return set()


def _save_checkpoint(path: Path, settled: set[str]) -> None:
    """Atomic tmp+rename write (mirrors TournamentState.save)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".cktmp")
    with os.fdopen(fd, "w") as fh:
        json.dump({"settled": sorted(settled), "updated_at": _now_iso()}, fh, indent=2)
    os.replace(tmp, path)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _distinct_cohort_contracts(decisions_path: Path) -> set[str]:
    """Distinct contract_ids from cohort (``v17_cohort_shadow``) decision rows.

    The cohort appends the SAME contract_id every cycle for a contract's whole
    pre-expiry life, so per-contract-id dedup is the correct grain: one
    settlement event fans out (in ValidatorOutcomeRecorder) to every decision
    row accumulated for that contract.
    """
    contracts: set[str] = set()
    if not decisions_path.exists():
        return contracts
    with decisions_path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            sig = row.get("signal") or {}
            strategy = sig.get("strategy") if isinstance(sig, dict) else None
            cid = row.get("contract_id")
            if strategy == COHORT_STRATEGY and cid:
                contracts.add(cid)
    return contracts


def _expiry_dt(extra: dict[str, Any]) -> datetime | None:
    """Build the UTC expiry datetime from a parsed contract's extra dict."""
    try:
        return datetime(
            int(extra["expiry_year"]),
            int(extra["expiry_month"]),
            int(extra["expiry_day"]),
            int(extra.get("expiry_hour_utc", 23)),
            int(extra.get("expiry_minute_utc", 59)),
            tzinfo=UTC,
        )
    except (KeyError, ValueError, TypeError):
        return None


def _spot_at_expiry(store: Any, asset: str, interval: str, expiry_dt: datetime) -> float | None:
    """Last close AT OR BEFORE expiry — the only look-ahead-safe spot source.

    ``CryptoDataStore.load(end=expiry_dt)`` returns rows with timestamp <=
    expiry; the last close is the settlement spot. Returns None if no bar
    exists at/before expiry (data gap or expiry older than retained history)
    so the caller leaves the contract UNSETTLED for a later run.
    """
    try:
        df = store.load(asset, interval, end=expiry_dt)
    except Exception:
        logger.debug("store.load failed for %s @ %s", asset, expiry_dt, exc_info=True)
        return None
    if df is None or len(df) == 0 or "close" not in getattr(df, "columns", []):
        return None
    try:
        return float(df["close"].iloc[-1])
    except (IndexError, ValueError, TypeError):
        return None


def settle(
    *,
    data_dir: str,
    decisions_path: Path,
    outcomes_path: Path,
    checkpoint_path: Path,
    interval: str = DEFAULT_INTERVAL,
    now: datetime | None = None,
) -> dict[str, int]:
    """Settle all newly-expired cohort contracts. Returns a counts summary."""
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.parser import CryptoContractParser
    from sibyl.learning.settlement_bus import SettlementEvent
    from sibyl.trading.validator_outcome_ledger import ValidatorOutcomeRecorder

    now = now or datetime.now(UTC)
    store = CryptoDataStore(data_dir)
    parser = CryptoContractParser()
    recorder = ValidatorOutcomeRecorder(decisions_path=decisions_path, outcomes_path=outcomes_path)
    settled = _load_checkpoint(checkpoint_path)

    contracts = _distinct_cohort_contracts(decisions_path)
    counts = {
        "cohort_contracts": len(contracts),
        "already_settled": 0,
        "future_expiry": 0,
        "unparseable": 0,
        "no_spot": 0,
        "settled_now": 0,
        "errors": 0,
    }

    for cid in sorted(contracts):
        if cid in settled:
            counts["already_settled"] += 1
            continue
        try:
            meta = parser.parse(cid)
            if meta is None or "expiry_year" not in (meta.extra or {}):
                counts["unparseable"] += 1
                continue
            extra = meta.extra
            expiry_dt = _expiry_dt(extra)
            if expiry_dt is None:
                counts["unparseable"] += 1
                continue
            if now < expiry_dt:
                counts["future_expiry"] += 1
                continue  # not yet expired — settle on a later run
            asset = str(extra["asset"])
            spot = _spot_at_expiry(store, asset, interval, expiry_dt)
            if spot is None:
                counts["no_spot"] += 1
                continue  # keep unsettled (NOT checkpointed) until data lands
            strike = float(extra["strike"])
            direction = str(extra.get("direction", "above"))
            market_yes = spot > strike if direction == "above" else spot < strike

            recorder.on_settlement(
                SettlementEvent(
                    contract_id=cid,
                    predicted_prob=0.5,  # unused by the recorder
                    outcome=bool(market_yes),
                    realized_pnl_cents=0,  # cohort sizes no orders
                    side="yes",  # recorder reads side from each decision snapshot
                    domain="crypto",
                    settled_at=expiry_dt,  # backdate so tournament window math is honest
                )
            )
            settled.add(cid)
            counts["settled_now"] += 1
        except Exception:
            counts["errors"] += 1
            logger.warning("settle failed for %s", cid, exc_info=True)

    if counts["settled_now"]:
        _save_checkpoint(checkpoint_path, settled)
    return counts


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--data-dir", default="data/crypto")
    p.add_argument("--decisions-path", default="data/validator_decisions.jsonl")
    p.add_argument("--outcomes-path", default="data/validator_outcomes.jsonl")
    p.add_argument("--checkpoint-path", default="data/cohort_settled_contracts.json")
    p.add_argument("--interval", default=DEFAULT_INTERVAL)
    p.add_argument("--json", action="store_true", help="Emit a JSON summary line.")
    args = p.parse_args(argv)

    counts = settle(
        data_dir=args.data_dir,
        decisions_path=Path(args.decisions_path),
        outcomes_path=Path(args.outcomes_path),
        checkpoint_path=Path(args.checkpoint_path),
        interval=args.interval,
    )
    logger.info("cohort settle: %s", counts)
    if args.json:
        print(json.dumps(counts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
