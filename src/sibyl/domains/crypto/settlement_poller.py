"""Crypto shadow-settlement poller — closes the cohort flywheel.

The v17 cohort records predictions (``validator_decisions.jsonl``) but holds no
positions, so nothing ever settles them and the tournament has no outcomes to
score. This poller is the missing arm: on a daily cadence it reads Kalshi's
AUTHORITATIVE ``result`` for each settled crypto contract and writes one
deduped outcome row per ``(contract_id, model_id)`` to
``validator_outcomes.jsonl`` — exactly what ``score_round_for_binary_challenger``
consumes.

Why poll Kalshi ``result`` instead of self-settling from price:
  * Authoritative ground truth — no oracle-divergence risk between our OHLCV and
    Kalshi's settlement source, and it sidesteps the bracket geometry entirely
    (we never recompute floor<=S<=cap; Kalshi already did).
  * ``GET /markets/{id}`` 404s ~2-3 days post-settlement, so a daily poller must
    catch each market inside its fresh window — hence a durable result cache
    (``data/settled_crypto_results.jsonl``) so a known result survives even if a
    later pass would 404, and a terminal NOT_FOUND sentinel so a missed market
    isn't re-queried forever.

Dedup: one outcome row per ``(contract_id, model_id)`` using that challenger's
LATEST decision prob. ``ValidatorOutcomeRecorder.on_settlement`` is deliberately
NOT used here — it fans out to every decision row (up to ~1,440/contract/day for
a 60s-cycle cohort), which would inflate ``n`` and make the Brier score
meaningless.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.crypto.parser import CRYPTO_PREFIXES
from sibyl.domains.crypto.settlement_rules import _parse_settlement_time
from sibyl.exchanges.kalshi.client import ContractNotFoundError

if TYPE_CHECKING:
    from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

DEFAULT_DECISIONS_PATH = "data/validator_decisions.jsonl"
DEFAULT_OUTCOMES_PATH = "data/validator_outcomes.jsonl"
DEFAULT_CACHE_PATH = "data/settled_crypto_results.jsonl"

# Terminal sentinel for a market that 404'd before we could read its result —
# the authoritative outcome is gone, so stop re-querying it forever.
NOT_FOUND = "__notfound__"


@dataclass
class PollResult:
    """Summary of one poll pass, for logging + tests."""

    n_candidates: int = 0  # distinct settle-due crypto contracts with unsettled rows
    n_settled: int = 0  # contracts we got a yes/no result for this pass
    n_outcomes_written: int = 0  # (contract, model_id) outcome rows appended
    n_not_found: int = 0  # contracts that 404'd (terminal)
    n_pending: int = 0  # settle-due but Kalshi result not finalized yet
    errors: dict[str, str] = field(default_factory=dict)


def _is_crypto(contract_id: str) -> bool:
    up = contract_id.upper()
    return any(up.startswith(p) for p in CRYPTO_PREFIXES)


class CryptoSettlementPoller:
    """Polls Kalshi for settled crypto results → deduped outcome rows."""

    def __init__(
        self,
        *,
        client: KalshiClient,
        decisions_path: str | Path = DEFAULT_DECISIONS_PATH,
        outcomes_path: str | Path = DEFAULT_OUTCOMES_PATH,
        cache_path: str | Path = DEFAULT_CACHE_PATH,
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        settle_grace_seconds: int = 0,
        max_settle_age_days: float = 5.0,
    ) -> None:
        self._client = client
        self._decisions_path = Path(decisions_path)
        self._outcomes_path = Path(outcomes_path)
        self._cache_path = Path(cache_path)
        self._now_fn = now_fn
        self._settle_grace_seconds = settle_grace_seconds
        # Contracts settled longer ago than this have aged out of Kalshi's
        # /markets/{id} window (~2-3d, 5d margin) — querying them only yields
        # 404s. Skipping them without a Kalshi call bounds the poll to the fresh
        # window regardless of how many stale decisions accumulate in the ledger.
        self._max_settle_age_seconds = max_settle_age_days * 86400.0

    # ── ledger reads ─────────────────────────────────────────────────

    def _latest_decisions(self) -> dict[str, dict[str, dict[str, Any]]]:
        """contract_id → {model_id → latest decision row} for crypto contracts."""
        out: dict[str, dict[str, dict[str, Any]]] = {}
        if not self._decisions_path.exists():
            return out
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
                if not cid or not _is_crypto(cid):
                    continue
                signal = row.get("signal") or {}
                model_id = signal.get("model_id")
                if model_id is None:
                    continue
                # Latest decision wins (file is append-ordered by time).
                out.setdefault(cid, {})[model_id] = row
        return out

    def _settled_pairs(self) -> set[tuple[str, str]]:
        """Already-written (contract_id, model_id) outcome rows (dedup set)."""
        seen: set[tuple[str, str]] = set()
        if not self._outcomes_path.exists():
            return seen
        with self._outcomes_path.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cid = row.get("contract_id")
                mid = row.get("model_id")
                if cid and mid is not None:
                    seen.add((cid, mid))
        return seen

    def _load_cache(self) -> dict[str, str]:
        """contract_id → result ("yes"/"no"/NOT_FOUND)."""
        cache: dict[str, str] = {}
        if not self._cache_path.exists():
            return cache
        with self._cache_path.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cid, res = row.get("contract_id"), row.get("result")
                if cid and res:
                    cache[cid] = res
        return cache

    def _append_cache(self, contract_id: str, result: str) -> None:
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        with self._cache_path.open("a") as fh:
            fh.write(json.dumps({"contract_id": contract_id, "result": result}) + "\n")

    # ── result fetch ─────────────────────────────────────────────────

    async def _fetch_result(self, contract_id: str) -> str | None:
        """Kalshi authoritative result: "yes"/"no", NOT_FOUND (404), or None (pending)."""
        try:
            contract = await self._client.get_contract(contract_id)
        except ContractNotFoundError:
            return NOT_FOUND
        result = (getattr(contract, "result", None) or "").lower()
        if result in ("yes", "no"):
            return result
        return None  # market exists but not finalized yet

    # ── outcome row ──────────────────────────────────────────────────

    @staticmethod
    def _build_row(
        decision: dict[str, Any],
        contract_id: str,
        model_id: str,
        result: str,
        settled_at: datetime,
        from_cache: bool = False,
    ) -> dict[str, Any]:
        """Outcome row matching ValidatorOutcomeRecorder._build_outcome_row schema."""
        from sibyl.trading.validator_outcome_ledger import compute_yes_prob, normalize_side

        signal = decision.get("signal") or {}
        side = str(signal.get("side", "yes")).lower()
        outcome_yes = result == "yes"
        outcome_correct = (side in ("yes", "side.yes") and outcome_yes) or (
            side in ("no", "side.no") and not outcome_yes
        )
        row = {
            "decided_at": decision.get("timestamp"),
            "settled_at": settled_at.isoformat(),
            "contract_id": contract_id,
            "domain": "crypto",
            "model_id": model_id,
            "decision": decision.get("decision"),
            "decision_confidence": decision.get("confidence"),
            "decision_reasoning": "auto:crypto_settlement_poller",
            "suggested_quantity": decision.get("suggested_quantity"),
            "signal_quantity": signal.get("quantity"),
            "signal_predicted_prob": signal.get("model_prob"),
            # ADR-021 #24 (YES-prob coherence): signal_predicted_prob is SIDE-
            # RELATIVE; the fail-closed Brier scorers read yes_prob only. The
            # decision snapshot's own yes_prob (stamped at decision time) wins;
            # a pre-fix decision falls back to side-conversion, honest because
            # the snapshot's side is authoritative.
            "side": normalize_side(side),
            "actual_outcome_yes": outcome_yes,
            "outcome_correct": outcome_correct,
            "realized_pnl_cents": 0,  # shadow cohort holds no position
            "from_cache": from_cache,
        }
        yes_prob = signal.get("yes_prob")
        if isinstance(yes_prob, bool) or not isinstance(yes_prob, (int, float)):
            yes_prob = compute_yes_prob(signal.get("model_prob"), side)
        if yes_prob is not None:
            row["yes_prob"] = float(yes_prob)
        # Carry the rolling-recal shadow + loop-safety fields through to the outcome row
        # (this is the LIVE crypto outcome writer — ValidatorOutcomeRecorder is NOT used
        # here, see module docstring). Without this, validator_outcomes for the crypto
        # v17 cohort — the ONLY cohort that emits these — would lack rolling_adjusted_prob
        # (forward shadow unmeasurable) and calibrated_prob (loop-safe refit a no-op).
        for key in ("calibrated_prob", "rolling_adjusted_prob", "rolling_recal_applied"):
            if key in signal:
                row[key] = signal[key]
        return row

    # ── main poll ────────────────────────────────────────────────────

    async def poll_once(self) -> PollResult:
        """One pass: settle every settle-due crypto contract with unwritten rows."""
        result = PollResult()
        now = self._now_fn()
        decisions = self._latest_decisions()
        if not decisions:
            return result
        settled_pairs = self._settled_pairs()
        cache = self._load_cache()

        rows_to_write: list[dict[str, Any]] = []
        for cid, by_model in decisions.items():
            # Which challengers for this contract still need an outcome row?
            pending_models = [m for m in by_model if (cid, m) not in settled_pairs]
            if not pending_models:
                continue
            # Settle-time gate: skip contracts that haven't settled yet.
            settle_dt = _parse_settlement_time(cid)
            if settle_dt is None:
                continue
            settle_utc = (
                settle_dt.astimezone(UTC) if settle_dt.tzinfo else settle_dt.replace(tzinfo=UTC)
            )
            age = (now - settle_utc).total_seconds()
            if age < self._settle_grace_seconds:
                continue  # not yet settled (+ grace)
            if age > self._max_settle_age_seconds:
                continue  # aged out of Kalshi's window — would only 404
            result.n_candidates += 1

            # Result: cache first, then live fetch.
            res = cache.get(cid)
            was_cached = res is not None
            if res is None:
                try:
                    res = await self._fetch_result(cid)
                except Exception as exc:  # noqa: BLE001 — one bad contract never blanks the pass
                    result.errors[cid] = f"fetch:{type(exc).__name__}"
                    logger.debug("settlement fetch failed for %s: %s", cid, exc, exc_info=True)
                    continue
                if res is not None:
                    self._append_cache(cid, res)
                    cache[cid] = res

            if res is None:
                result.n_pending += 1
                age_h = (now - settle_utc).total_seconds() / 3600.0
                if age_h >= 24:
                    logger.warning(
                        "crypto contract %s settle-due %.1fh ago but Kalshi result "
                        "not finalized; will 404 soon (loss risk)",
                        cid,
                        age_h,
                    )
                continue
            if res == NOT_FOUND:
                result.n_not_found += 1
                continue

            result.n_settled += 1
            for model_id in pending_models:
                rows_to_write.append(
                    self._build_row(
                        by_model[model_id], cid, model_id, res, settle_utc, from_cache=was_cached
                    )
                )

        if rows_to_write:
            self._outcomes_path.parent.mkdir(parents=True, exist_ok=True)
            with self._outcomes_path.open("a") as fh:
                for row in rows_to_write:
                    fh.write(json.dumps(row, default=str) + "\n")
            result.n_outcomes_written = len(rows_to_write)
        return result


def run_poll_sync(
    *,
    decisions_path: str | Path = DEFAULT_DECISIONS_PATH,
    outcomes_path: str | Path = DEFAULT_OUTCOMES_PATH,
    cache_path: str | Path = DEFAULT_CACHE_PATH,
) -> PollResult:
    """Construct a Kalshi client + run one poll pass. systemd-oneshot entrypoint."""
    import asyncio

    from sibyl.exchanges.kalshi.auth import KalshiAuth
    from sibyl.exchanges.kalshi.client import KalshiClient

    async def _run() -> PollResult:
        client = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
        try:
            poller = CryptoSettlementPoller(
                client=client,
                decisions_path=decisions_path,
                outcomes_path=outcomes_path,
                cache_path=cache_path,
            )
            return await poller.poll_once()
        finally:
            close = getattr(client, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass

    return asyncio.run(_run())
