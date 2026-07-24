"""Aged-open settlement reconciler — closes the M5 measurement gap (ADR-026).

Open ``alpha_event_ledger`` rows whose contract has certainly resolved but whose
settlement never arrived age OPEN forever: ``measurement_health``'s
``stale_open`` invariant FAILs and the prediction is never scored. The dominant
cause is Kalshi's API rotation — ``GET /markets/{id}`` 404s ~2-3 days
post-settlement (see ``domains/crypto/settlement_poller.py``), so any settle
window the live sweep misses (daemon outage, incident) is unreachable by the
poller forever after.

This reconciler back-fills those rows from a strict source hierarchy
(panel-adjudicated, 2026-07-24):

1. **Cache replay** — ``data/settled_crypto_results.jsonl``, the settlement
   poller's durable result cache. Authoritative Kalshi ``result`` values
   captured contemporaneously; ground truth.
2. **Bulk API** — one bounded attempt via ``GET /markets?tickers=…`` (chunked)
   then ``GET /events/{event_ticker}`` for stragglers: the list/event endpoints
   retain settled-market history longer than the single-market GET.
3. **Quarantine** — contracts the API pass DEFINITIVELY verified gone are
   quarantined with an explicit reason (``quarantined=TRUE`` rows are excluded
   from ALL scoreboard + measurement-health accounting, migration 052).
   Deliberately NO price-derived settlement: quarantine is exclusion, never
   fabrication — the removal decision never sees what the outcome would have
   been (outcome-orthogonal by construction), while a derived outcome could
   fabricate skill. The conservative direction for a gate that feeds
   autonomous promotion. A flag-gated ε-guarded derivation may land later as a
   sensitivity check, never as promotion input.

Per-contract (not per-event) policy: a recoverable leg of a partially-lost
scalar-bracket event is still settled — the RPS completeness gate independently
refuses to score incomplete partitions, so partial recovery never fabricates an
event score, and real ground truth is never discarded.

Provenance: recovered rows are stamped ``settle_reason='reconciler_cache'`` /
``'reconciler_api'`` (vs the live sweep's ``'forecast'``) so reconciled
settlements are forever distinguishable. No scoreboard reader filters on
``settle_reason`` — reconciled rows score normally.

Observe-only with respect to trading: touches only the measurement ledger,
never positions, never the live order path. Idempotent: settled rows leave the
aged-open set; quarantined rows are excluded by every query here.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.markets.base import ContractNotFoundError
from sibyl.monitoring.measurement_health import aged_open_predicate

if TYPE_CHECKING:
    from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

DEFAULT_CACHE_PATH = "data/settled_crypto_results.jsonl"

# settle_reason provenance stamps (vs the live settle sweep's "forecast").
SETTLE_REASON_CACHE = "reconciler_cache"
SETTLE_REASON_API = "reconciler_api"

# quarantine_reason for rows whose authoritative result is gone: the contract
# rotated out of Kalshi's API before any capture path saw its result. Stable
# machine-groupable string (mirrors the migration-052 reason convention).
QUARANTINE_REASON_API_LOST = "reconciler:api_lost_pre_capture"

# GET /markets?tickers=… chunk size (Kalshi caps page size at 200; stay small
# so one bad ticker can't poison a large batch).
_TICKER_CHUNK = 50
# Bound the per-run straggler fan-out: one GET /events/{ticker} per event, at
# most this many events per pass. The daily timer drains any remainder.
_MAX_EVENT_LOOKUPS = 60


@dataclass
class ReconcileSummary:
    """One reconcile pass, for logging/JSON output + tests."""

    domain: str
    dry_run: bool
    n_aged_rows: int = 0  # open ledger rows past the stale window
    n_contracts: int = 0  # distinct aged-open contracts
    n_settled_cache: int = 0  # contracts settled from the JSONL cache
    n_settled_api: int = 0  # contracts settled from the bulk-API attempt
    n_quarantined: int = 0  # contracts quarantined (result unrecoverable)
    n_left_open: int = 0  # contracts NOT resolved AND NOT quarantine-eligible
    n_api_unresolved: int = 0  # contracts the API returned as live/unresolved
    n_rows_settled: int = 0  # ledger rows back-filled
    n_rows_quarantined: int = 0  # ledger rows quarantined
    n_api_errors: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "dry_run": self.dry_run,
            "n_aged_rows": self.n_aged_rows,
            "n_contracts": self.n_contracts,
            "n_settled_cache": self.n_settled_cache,
            "n_settled_api": self.n_settled_api,
            "n_quarantined": self.n_quarantined,
            "n_left_open": self.n_left_open,
            "n_api_unresolved": self.n_api_unresolved,
            "n_rows_settled": self.n_rows_settled,
            "n_rows_quarantined": self.n_rows_quarantined,
            "n_api_errors": self.n_api_errors,
            "errors": self.errors,
        }


@dataclass
class ApiFetchResult:
    """Outcome of the bounded tier-2 bulk-API attempt.

    ``checked`` is the set of contract_ids DEFINITIVELY consulted — covered by
    a successful tickers-chunk query, or whose LEDGER-SOURCED event lookup
    completed (success OR an authoritative 404 = "rotated out"). Quarantine
    eligibility requires membership here: a contract skipped by a transport
    error or the per-run event-lookup cap was never actually verified missing,
    so it stays open for the next pass instead of being quarantined unverified.

    ``unresolved`` is the set of contract_ids the API returned as EXISTING but
    without a terminal result — the market is live/unresolved, NOT rotated
    out. These are never quarantine-eligible (panel blocker: quarantining a
    returned-but-unresolved market permanently deletes a live prediction from
    the sample — the exact unverified-quarantine path the design forbids).
    Their presence in an aged-open sweep usually means a mis-sized stale
    window or a genuinely long-horizon contract.
    """

    results: dict[str, str] = field(default_factory=dict)
    checked: set[str] = field(default_factory=set)
    unresolved: set[str] = field(default_factory=set)
    n_errors: int = 0


# Distinct aged-open (contract × model × version) groups for one domain. The
# aged predicate is inlined per-domain from ``aged_open_predicate`` (class
# overrides included). ``event_ticker`` is contract-constant, so MAX() is just
# "pick the value".
_AGED_OPEN_SELECT_TEMPLATE = (
    "SELECT contract_id, model_id, model_version, "
    "COUNT(*) AS n_rows, MIN(predicted_at) AS oldest_predicted_at, "
    "MAX(event_ticker) AS event_ticker "
    "FROM alpha_event_ledger "
    "WHERE domain = %s AND settled_at IS NULL "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND COALESCE(quarantined, FALSE) = FALSE "
    "AND ({aged_predicate}) "
    "GROUP BY contract_id, model_id, model_version "
    "ORDER BY contract_id, model_id, model_version"
)

_QUARANTINE_UPDATE = (
    "WITH upd AS ("
    "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
    "WHERE contract_id = %s AND domain = %s AND settled_at IS NULL "
    "AND COALESCE(quarantined, FALSE) = FALSE "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "RETURNING 1) SELECT count(*) FROM upd"
)


def _load_result_cache(cache_path: str | Path) -> dict[str, str]:
    """contract_id → "yes"/"no" from the poller's durable cache.

    Skips the poller's terminal ``"__notfound__"`` sentinel — for the
    reconciler that means "cache has no result", not a result.
    """
    cache: dict[str, str] = {}
    path = Path(cache_path)
    if not path.exists():
        return cache
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            cid, res = row.get("contract_id"), row.get("result")
            if cid and res in ("yes", "no"):
                cache[str(cid)] = str(res)
    return cache


def _settlement_time_for(contract_id: str, fallback: datetime) -> datetime:
    """Best-effort true settlement time from the ticker's embedded expiry.

    Crypto tickers embed their settle datetime (``KXETH-26JUL0517-B1500`` →
    2026-07-05 17:00 ET); reuse the poller's parser. Unparseable → ``fallback``
    (the reconcile run time — honest enough for measurement, which only needs
    ``settled_at IS NOT NULL`` and coarse ordering).
    """
    try:
        from sibyl.domains.crypto.settlement_rules import _parse_settlement_time

        parsed = _parse_settlement_time(contract_id)
        if parsed is not None:
            return parsed.astimezone(UTC)
    except Exception:  # noqa: BLE001 — parser is best-effort by contract
        logger.debug("settlement-time parse failed for %s", contract_id, exc_info=True)
    return fallback


class SettlementReconciler:
    """Back-fill aged-open ledger rows: cache → bulk API → quarantine."""

    def __init__(
        self,
        db: Any,
        *,
        ledger: AlphaEventLedger | None = None,
        cache_path: str | Path = DEFAULT_CACHE_PATH,
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._db = db
        self._ledger = ledger if ledger is not None else AlphaEventLedger(db)
        self._cache_path = Path(cache_path)
        self._now_fn = now_fn

    # ── discovery ────────────────────────────────────────────────────

    def find_aged_open(
        self, domain: str, *, window_hours: int | None = None
    ) -> list[dict[str, Any]]:
        """Aged-open (contract × model × version) groups for ``domain``.

        The aged predicate is ``measurement_health.aged_open_predicate`` — the
        SAME per-domain windows AND per-class overrides the ``stale_open``
        invariant uses (single source of truth): the reconciler acts exactly on
        the set the invariant pages about, never on in-flight rows and never on
        open-by-design classes inside their class window (panel blocker: a flat
        window here would sweep NFL season futures into quarantine).
        An explicit ``window_hours`` overrides everything (operator escape
        hatch for ad-hoc sweeps).
        """
        now = self._now_fn()
        if window_hours is not None:
            predicate, pred_params = (
                "predicted_at < %s",
                (now - timedelta(hours=window_hours),),
            )
        else:
            predicate, pred_params = aged_open_predicate(domain, now)
        sql = _AGED_OPEN_SELECT_TEMPLATE.format(aged_predicate=predicate)
        rows = self._db.fetch_all_dicts(sql, (domain, *pred_params))
        return list(rows)

    # ── result recovery ──────────────────────────────────────────────

    async def _fetch_api_results(
        self, client: KalshiClient, groups: list[dict[str, Any]]
    ) -> ApiFetchResult:
        """One bounded bulk-API attempt: contract_id → "yes"/"no".

        Pass 1: ``GET /markets?tickers=…`` in chunks (list endpoints retain
        settled markets longer than the single-market GET). Pass 2: per-event
        ``GET /events/{ticker}`` for contracts still result-less, capped at
        ``_MAX_EVENT_LOOKUPS`` events per run.

        ``ContractNotFoundError`` (404) on a LEDGER-SOURCED event lookup is NOT
        an error — it is Kalshi's authoritative "rotated out", which marks the
        event's contracts as checked (and thus quarantine-eligible). A 404 on a
        ticker we merely GUESSED (event_ticker column NULL → derived by
        stripping the strike leg) proves nothing and promotes nothing.
        Transport/5xx failures ARE errors and leave their contracts unchecked.
        A market RETURNED by either pass without a terminal result is recorded
        ``unresolved`` — it exists and is live, so it is never
        quarantine-eligible no matter what marked it checked.
        """
        contract_ids = sorted({str(g["contract_id"]) for g in groups})
        out = ApiFetchResult()

        def _record_market(m: dict[str, Any]) -> None:
            tid = m.get("ticker") or m.get("contract_id")
            if not tid:
                return
            res = (m.get("result") or "").lower()
            if res in ("yes", "no"):
                out.results[str(tid)] = res
                out.unresolved.discard(str(tid))
            elif str(tid) not in out.results:
                # Present in the response but not finalized — live market.
                out.unresolved.add(str(tid))

        for i in range(0, len(contract_ids), _TICKER_CHUNK):
            chunk = contract_ids[i : i + _TICKER_CHUNK]
            try:
                markets = await client.get_markets(tickers=chunk)
            except Exception as exc:  # noqa: BLE001 — bounded attempt, never raise
                out.n_errors += 1
                logger.warning("reconciler: tickers-chunk fetch failed: %s", exc)
                continue
            # A successful list query authoritatively covers every ticker asked
            # for — absent tickers are "rotated out", not "unchecked".
            out.checked.update(chunk)
            for m in markets:
                _record_market(m)

        # Pass 2: per-event lookups for contracts still WITHOUT a result (a
        # chunk marks them checked, but the event endpoint may still know the
        # result the list omitted). Prefer the row's own event_ticker (ledger
        # column); fall back to stripping the strike leg — but remember which
        # tickers were guessed.
        event_contracts: dict[str, list[str]] = {}
        event_is_ledger_sourced: dict[str, bool] = {}
        for g in groups:
            cid = str(g["contract_id"])
            if cid in out.results:
                continue
            ledger_ev = g.get("event_ticker")
            ev = str(ledger_ev) if ledger_ev else cid.rsplit("-", 1)[0]
            event_contracts.setdefault(ev, []).append(cid)
            event_is_ledger_sourced[ev] = event_is_ledger_sourced.get(ev, False) or bool(ledger_ev)
        for ev in sorted(event_contracts)[:_MAX_EVENT_LOOKUPS]:
            try:
                event = await client.get_event(ev)
            except ContractNotFoundError:
                if event_is_ledger_sourced[ev]:
                    # Authoritative: the event itself is gone from the API.
                    out.checked.update(event_contracts[ev])
                # else: 404 on a GUESSED ticker proves nothing — leave unchecked.
                continue
            except Exception as exc:  # noqa: BLE001
                out.n_errors += 1
                logger.warning("reconciler: event fetch failed for %s: %s", ev, exc)
                continue
            out.checked.update(event_contracts[ev])
            for m in event.get("markets", []):
                _record_market(m)
        if len(event_contracts) > _MAX_EVENT_LOOKUPS:
            logger.info(
                "reconciler: event-lookup cap hit (%d of %d events tried) — "
                "the daily timer drains the remainder",
                _MAX_EVENT_LOOKUPS,
                len(event_contracts),
            )
        return out

    # ── executors ────────────────────────────────────────────────────

    def _settle_group(
        self,
        group: dict[str, Any],
        result: str,
        settle_reason: str,
        summary: ReconcileSummary,
    ) -> int:
        """Back-fill one (contract × model × version) group. Returns rows settled."""
        contract_id = str(group["contract_id"])
        settled_at = _settlement_time_for(contract_id, self._now_fn())
        n = self._ledger.mark_settled_forecasts(
            contract_id=contract_id,
            model_id=str(group["model_id"]),
            model_version=group["model_version"],
            outcome=(result == "yes"),
            realized_value=None,
            settled_at=settled_at,
            settle_reason=settle_reason,
        )
        if n == 0:
            # mark_settled_forecasts is fail-soft (0 = no-DB / nothing-open /
            # error) — surface it, a reconciler that silently no-ops is worse
            # than one that pages.
            summary.errors.append(f"settle returned 0 rows: {contract_id}")
        return n

    def _quarantine_contract(self, contract_id: str, domain: str) -> int:
        """Quarantine ALL open rows for one contract. Returns rows flagged."""
        try:
            row = self._db.execute_returning(
                _QUARANTINE_UPDATE,
                (QUARANTINE_REASON_API_LOST, str(contract_id), domain),
            )
        except Exception:
            logger.warning("reconciler: quarantine failed for %s", contract_id, exc_info=True)
            return 0
        return int(row[0]) if row else 0

    # ── orchestration ────────────────────────────────────────────────

    def reconcile(
        self,
        domain: str = "crypto",
        *,
        dry_run: bool = True,
        api: ApiFetchResult | None = None,
    ) -> ReconcileSummary:
        """One reconcile pass over ``domain``'s aged-open rows.

        ``api`` is the (already-fetched) tier-2 bulk-API attempt — the async
        fetch happens OUTSIDE this sync method (see ``run_reconcile_sync``);
        pass ``None`` to run cache-only. Disposition per contract: cache wins
        (contemporaneous capture), then API result, then quarantine — but ONLY
        for contracts the API pass definitively checked (``api.checked``).
        Cache-only runs and API-skipped contracts are left open for the next
        pass (``n_left_open``), never quarantined unverified. Dry-run reports
        the full would-be disposition without writing.
        """
        summary = ReconcileSummary(domain=domain, dry_run=dry_run)
        groups = self.find_aged_open(domain)
        summary.n_aged_rows = sum(int(g.get("n_rows") or 0) for g in groups)
        contracts = sorted({str(g["contract_id"]) for g in groups})
        summary.n_contracts = len(contracts)
        api = api if api is not None else ApiFetchResult()
        summary.n_api_errors = api.n_errors
        if not groups:
            return summary

        cache = _load_result_cache(self._cache_path)

        by_contract: dict[str, list[dict[str, Any]]] = {}
        for g in groups:
            by_contract.setdefault(str(g["contract_id"]), []).append(g)

        for cid in contracts:
            cgroups = by_contract[cid]
            n_open = sum(int(g.get("n_rows") or 0) for g in cgroups)
            if cid in cache:
                summary.n_settled_cache += 1
                if dry_run:
                    summary.n_rows_settled += n_open
                else:
                    for g in cgroups:
                        summary.n_rows_settled += self._settle_group(
                            g, cache[cid], SETTLE_REASON_CACHE, summary
                        )
            elif cid in api.results:
                summary.n_settled_api += 1
                if dry_run:
                    summary.n_rows_settled += n_open
                else:
                    for g in cgroups:
                        summary.n_rows_settled += self._settle_group(
                            g, api.results[cid], SETTLE_REASON_API, summary
                        )
            elif cid in api.unresolved:
                # The API RETURNED this market without a terminal result — it
                # exists and is live (long-horizon contract, or a mis-sized
                # stale window). Never quarantine a market known to exist.
                summary.n_api_unresolved += 1
                summary.n_left_open += 1
            elif cid in api.checked:
                summary.n_quarantined += 1
                if dry_run:
                    # NOTE: dry-run counts the AGED rows; execute quarantines
                    # ALL open rows of the contract (a verified-gone contract
                    # can never settle its fresh rows either), so the execute
                    # count can exceed this estimate.
                    summary.n_rows_quarantined += n_open
                else:
                    n_q = self._quarantine_contract(cid, domain)
                    summary.n_rows_quarantined += n_q
                    if n_q == 0:
                        # Mirrors the settle path: a quarantine that flags
                        # nothing (racing settle? DB error?) must be visible.
                        summary.errors.append(f"quarantine flagged 0 rows: {cid}")
            else:
                summary.n_left_open += 1

        logger.info(
            "reconciler[%s]%s: %d aged rows / %d contracts → cache=%d api=%d "
            "quarantined=%d left_open=%d unresolved=%d "
            "(rows settled=%d quarantined=%d, api_errors=%d)",
            domain,
            " DRY-RUN" if dry_run else "",
            summary.n_aged_rows,
            summary.n_contracts,
            summary.n_settled_cache,
            summary.n_settled_api,
            summary.n_quarantined,
            summary.n_left_open,
            summary.n_api_unresolved,
            summary.n_rows_settled,
            summary.n_rows_quarantined,
            summary.n_api_errors,
        )
        return summary


def run_reconcile_sync(
    *,
    domain: str = "crypto",
    dry_run: bool = True,
    use_api: bool = True,
    cache_path: str | Path = DEFAULT_CACHE_PATH,
) -> ReconcileSummary:
    """Construct DB + Kalshi client, run one reconcile pass. Oneshot entrypoint.

    The tier-2 API fetch runs even under ``dry_run`` (reads are side-effect
    free) so the dry-run report shows the TRUE would-be disposition.
    """
    import asyncio

    from sibyl.db import SibylDatabase

    db = SibylDatabase.from_env()
    reconciler = SettlementReconciler(db, cache_path=cache_path)

    api = ApiFetchResult()
    if use_api:
        groups = reconciler.find_aged_open(domain)
        # Only fetch for contracts the cache can't already cover.
        cache = _load_result_cache(cache_path)
        missing = [g for g in groups if str(g["contract_id"]) not in cache]
        if missing:

            async def _fetch() -> ApiFetchResult:
                from sibyl.exchanges.kalshi.auth import KalshiAuth
                from sibyl.exchanges.kalshi.client import KalshiClient

                client = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
                try:
                    return await reconciler._fetch_api_results(client, missing)
                finally:
                    close = getattr(client, "close", None)
                    if close is not None:
                        try:
                            await close()
                        except Exception:  # noqa: BLE001
                            pass

            try:
                api = asyncio.run(_fetch())
            except Exception as exc:  # noqa: BLE001 — API tier is best-effort
                logger.warning("reconciler: bulk-API tier failed entirely: %s", exc)
                api = ApiFetchResult(n_errors=1)

    return reconciler.reconcile(domain, dry_run=dry_run, api=api)
