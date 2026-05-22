"""Covered-call shadow analyzer (task O2 / W6 / #36).

Substrate for the eventual covered-call shadow soak. This module just
*logs* proposed covered-call trades for each Festina HOLD position
without executing, simulating fills, or tracking shadow PnL — those
land in follow-up PRs once the data spine is validated.

Reads:
    ${IPC_BASE_DIR:-/tmp/sibyl-dx}/festina_conviction.json
        (written by `sibyl festina execute`, schema FestinaConvictionQueue)
    data/paper_equities_state.json
        (Festina paper-equity holdings, qty per ticker)

For each HOLD position with ≥100 shares:
    1. Fetch options chain from Alpaca filtered to:
          option_type="call", strike ≥ spot, expiry in 21–45 days.
    2. Fetch snapshots for the resulting OCC symbols (IV + greeks).
    3. Compute optimal-OTM strike per Israelov & Nielsen (2015):
          K* = spot × exp(0.50 × σ × sqrt(τ))
       Pick the listed strike closest to K*.
    4. Emit one JSONL line per proposal to
       `data/covered_call_proposals.jsonl` with:
          {ts, ticker, shares, contracts, strike, expiry, mid_premium,
           iv, delta, theta, conviction, target_strike}.

Deferred to follow-ups:
    * Shadow position tracking / fill simulation.
    * The 4-week soak gate (IC vs Tuesday close, assignment rate, theta accounting).
    * `[strategy.covered_call]` config schema additions.
    * Dashboard panel.
    * Promotion path into OCaml execution.

CLI:
    sibyl-cc-analyze --once
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


PROJECT_ROOT = Path(__file__).resolve().parents[4]
IPC_DIR = Path(os.environ.get("IPC_BASE_DIR", "/tmp/sibyl-dx"))
CONVICTION_FILE = IPC_DIR / "festina_conviction.json"
EQUITIES_STATE_FILE = PROJECT_ROOT / "data" / "paper_equities_state.json"
SPOT_PRICES_FILE = IPC_DIR / "spot_prices.json"
PROPOSALS_FILE = PROJECT_ROOT / "data" / "covered_call_proposals.jsonl"

# Israelov & Nielsen (2015) — half-sigma OTM is the empirical-sweet-spot
# tradeoff between theta capture and assignment risk for equity covered
# calls. Configurable later if we want per-ticker tuning.
OTM_FACTOR = 0.50

# Tenor band, in days. Mirrors typical retail covered-call practice
# (sell 30d-ish, roll before pin risk).
EXPIRY_MIN_DAYS = 21
EXPIRY_MAX_DAYS = 45

# Min shares to consider — 100 = 1 standard option contract. Round-lots
# only; fractional-share holdings are ignored at the analyzer level.
MIN_SHARES = 100


@dataclass(frozen=True)
class CoveredCallProposal:
    """One proposed covered-call trade. Logged, not executed."""

    ts: str
    ticker: str
    shares: int
    contracts: int
    strike: float
    target_strike: float  # K* from the Israelov formula, pre-snap-to-listed-strike
    expiry: str
    occ_symbol: str
    mid_premium: float
    iv: float
    delta: float
    theta: float
    conviction: float
    spot: float
    tau_days: int


# ── IO helpers (pure, monkeypatchable for tests) ────────────────────────


def _load_holds_with_shares(
    conviction_path: Path | None = None,
    state_path: Path | None = None,
) -> dict[str, tuple[int, float]]:
    """Return {ticker: (shares_held, conviction_composite)} for HOLD verdicts
    with ≥MIN_SHARES. Empty dict when either source is missing/malformed.

    Defaults are read from the module-level CONVICTION_FILE / EQUITIES_STATE_FILE
    at call time (not at def time) so monkeypatch on the module attributes
    works in tests.
    """
    if conviction_path is None:
        conviction_path = CONVICTION_FILE
    if state_path is None:
        state_path = EQUITIES_STATE_FILE
    if not conviction_path.exists() or not state_path.exists():
        logger.info(
            "missing input: conviction=%s state=%s",
            conviction_path.exists(),
            state_path.exists(),
        )
        return {}
    try:
        conviction = json.loads(conviction_path.read_text())
        state = json.loads(state_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("input read failed: %s", exc)
        return {}

    positions = state.get("positions") or {}
    out: dict[str, tuple[int, float]] = {}
    for entry in conviction.get("tickers", []):
        verdict = entry.get("verdict", "")
        if verdict != "HOLD":
            continue
        ticker = entry.get("ticker", "").upper()
        if not ticker:
            continue
        pos = positions.get(ticker) or {}
        try:
            shares = int(float(pos.get("qty", "0")))
        except (TypeError, ValueError):
            shares = 0
        if shares < MIN_SHARES:
            continue
        out[ticker] = (shares, float(entry.get("composite", 0.0)))
    return out


def _load_spot(ticker: str, spot_path: Path | None = None) -> float | None:
    """Read the latest spot for ticker from spot_prices.json. None if missing."""
    if spot_path is None:
        spot_path = SPOT_PRICES_FILE
    if not spot_path.exists():
        return None
    try:
        payload = json.loads(spot_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    prices = payload.get("prices") or {}
    val = prices.get(ticker.upper())
    if isinstance(val, (int, float)) and val > 0:
        return float(val)
    return None


def _pick_target_strike(spot: float, iv: float, tau_days: int) -> float:
    """Israelov-Nielsen half-sigma OTM target."""
    tau_years = max(tau_days, 1) / 365.0
    return spot * math.exp(OTM_FACTOR * max(iv, 1e-6) * math.sqrt(tau_years))


def _nearest_listed_strike(contracts: list[Any], target: float) -> Any | None:
    """Pick the listed-strike contract closest to target. Ties → lower strike
    (more conservative, less assignment risk)."""
    if not contracts:
        return None
    return min(
        contracts,
        key=lambda c: (
            abs(getattr(c, "strike_price", 0.0) - target),
            getattr(c, "strike_price", 0.0),
        ),
    )


def _expiry_window(today: datetime) -> tuple[str, str]:
    """ISO date window for chain filtering."""
    return (
        (today + timedelta(days=EXPIRY_MIN_DAYS)).date().isoformat(),
        (today + timedelta(days=EXPIRY_MAX_DAYS)).date().isoformat(),
    )


def _append_jsonl(path: Path, proposals: list[CoveredCallProposal]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for p in proposals:
            f.write(json.dumps(asdict(p)) + "\n")


# ── Async core ──────────────────────────────────────────────────────────


async def analyze(
    client: Any,
    *,
    now: datetime | None = None,
) -> list[CoveredCallProposal]:
    """Build the proposal list. Pure given client + filesystem; no writes."""
    today = now or datetime.now(UTC)
    holds = _load_holds_with_shares()
    if not holds:
        logger.info("no HOLD positions with >= %d shares; nothing to propose", MIN_SHARES)
        return []

    expiry_gte, expiry_lte = _expiry_window(today)
    proposals: list[CoveredCallProposal] = []

    for ticker, (shares, conviction) in sorted(holds.items()):
        spot = _load_spot(ticker)
        if spot is None or spot <= 0:
            logger.info("skip %s: no spot price in IPC", ticker)
            continue
        try:
            contracts = await client.get_options_chain(
                ticker,
                expiration_date_gte=expiry_gte,
                expiration_date_lte=expiry_lte,
                option_type="call",
                strike_price_gte=spot,
            )
        except Exception as exc:  # noqa: BLE001 — analyzer must not abort on one bad ticker
            logger.warning("get_options_chain failed for %s: %s", ticker, exc)
            continue
        if not contracts:
            logger.info("skip %s: no listed calls in window", ticker)
            continue

        # Snapshot the candidate strikes to get IV (need for K* + premium).
        # Cap to first 20 strikes per ticker to keep the snapshot request bounded.
        occ_syms = [getattr(c, "symbol", "") for c in contracts[:20] if getattr(c, "symbol", "")]
        try:
            snapshots = await client.get_options_snapshot(occ_syms) if occ_syms else {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("get_options_snapshot failed for %s: %s", ticker, exc)
            continue

        # Average IV across the snapshot to pick K* (single IV → single K*),
        # then snap to the listed strike closest to K*.
        ivs = [s.implied_volatility for s in snapshots.values() if s.implied_volatility > 0]
        if not ivs:
            logger.info("skip %s: no positive IV in chain snapshot", ticker)
            continue
        avg_iv = sum(ivs) / len(ivs)

        # Use the median tenor for the K* calc — chain may have multiple
        # expiries within the window.
        median_tau = (EXPIRY_MIN_DAYS + EXPIRY_MAX_DAYS) // 2
        target = _pick_target_strike(spot, avg_iv, median_tau)
        winner = _nearest_listed_strike(contracts[:20], target)
        if winner is None:
            continue
        snap = snapshots.get(getattr(winner, "symbol", ""))
        if snap is None:
            logger.info(
                "skip %s: chosen strike %s has no snapshot", ticker, getattr(winner, "symbol", "")
            )
            continue

        mid = (snap.bid_price + snap.ask_price) / 2 if snap.ask_price > 0 else snap.last_price
        try:
            tau_days = (
                datetime.fromisoformat(winner.expiration_date).replace(tzinfo=UTC) - today
            ).days
        except (TypeError, ValueError):
            tau_days = median_tau

        proposals.append(
            CoveredCallProposal(
                ts=today.isoformat(),
                ticker=ticker,
                shares=shares,
                contracts=shares // 100,
                strike=float(winner.strike_price),
                target_strike=float(target),
                expiry=winner.expiration_date,
                occ_symbol=winner.symbol,
                mid_premium=float(mid),
                iv=float(snap.implied_volatility),
                delta=float(snap.delta),
                theta=float(snap.theta),
                conviction=float(conviction),
                spot=float(spot),
                tau_days=int(tau_days),
            )
        )

    return proposals


async def run_once(out_path: Path = PROPOSALS_FILE) -> int:
    """One-shot driver. Returns 0 on success, 1 when client init failed."""
    try:
        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient
    except ImportError:
        logger.error("Alpaca client unavailable")
        return 1

    # Per docs/exchanges convention: the auth class provides from_env(),
    # not the client. Client is constructed from the resolved auth.
    try:
        client = AlpacaClient(AlpacaAuth.from_env())
    except Exception as exc:  # noqa: BLE001
        logger.error("AlpacaClient init from env failed: %s", exc)
        return 1

    try:
        proposals = await analyze(client)
    finally:
        # AlpacaClient may hold an httpx.AsyncClient; close if available.
        close = getattr(client, "close", None) or getattr(client, "aclose", None)
        if close is not None:
            try:
                if asyncio.iscoroutinefunction(close):
                    await close()
                else:
                    close()
            except Exception:  # noqa: BLE001
                pass

    if proposals:
        _append_jsonl(out_path, proposals)
        logger.info("wrote %d covered-call proposals to %s", len(proposals), out_path)
    else:
        logger.info("0 proposals — nothing written")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one analysis cycle and exit (default behavior; kept for clarity).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=PROPOSALS_FILE,
        help=f"Output JSONL path (default: {PROPOSALS_FILE}).",
    )
    args = parser.parse_args(argv)
    _ = args.once

    return asyncio.run(run_once(out_path=args.out))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
