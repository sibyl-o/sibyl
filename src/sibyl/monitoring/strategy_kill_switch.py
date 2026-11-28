"""Per-strategy kill-switch automation (post-hail-mary item #3).

Checks per-strategy realized drawdown over a rolling window and writes a
halt file the orchestrators read at startup. Alerts Slack on trip.

State shape
-----------
``data/kill_switches/{strategy}.halted`` — existence = strategy halted.
Contains a single JSON object:
    {"halted_at": "...", "reason": "dd_exceeded=15.3%", "cleared_at": null}

Orchestrators (funding_orchestrator, put_write_orchestrator) can call
``is_halted(strategy)`` at the start of each cycle. If True, skip the
cycle entirely.

The CLI command ``sibyl rec clear-halt <strategy> [--reason]`` lets the
operator acknowledge + reset the halt manually.

Usage (systemd):
    sibyl kill-switches check    # run every 15 min via timer

Design choices:
- DD computed over the realized PnL series of FILLED recs in the last
  ``window_days`` (default 30). This is strategy-level, not per-trade.
- Trip threshold per strategy pulled from a config dict; default 10%
  for all.
- Once tripped, halt persists until operator clears — matches the
  operator's stated preference (manual review > full automation).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.monitoring.recommendations import RecommendationQueue

logger = logging.getLogger(__name__)


# Per-strategy DD trip thresholds. Starting point; operator tunes live.
DEFAULT_TRIP_THRESHOLDS = {
    "put_write": 0.12,  # 12% — consistent with PutWriteConfig.max_drawdown_pct
    "funding_harvest": 0.05,  # 5%  — funding arb should be low-DD by construction
    # festina auto-latch is intentionally ABOVE the execute-time Item ② halt
    # (festina_cli --halt-drawdown default 0.15): the OVERRIDABLE execute halt
    # fires at 15% (operator can still place a de-risking order with
    # --override-drawdown-halt) BEFORE this UNBYPASSABLE 20% file-halt latches.
    # INVARIANT: keep this strictly > the execute-time halt_drawdown default, or
    # an operator can't de-risk between the two. ADR-020 follow-up.
    "festina": 0.20,  # 20% — hard auto-latch backstop (NAV vs HWM, not per-trade)
    # basis_harvest (ADR-022 cash-and-carry sleeve): pre-registered DD flatten+halt
    # tier is 10% (spec 2026-07-03, global-constraints §Evidence-bar). The
    # orchestrator writes the halt file directly when observed DD breaches this;
    # this entry keeps the shared kill-switch check + dashboard aware of the sleeve.
    "basis_harvest": 0.10,
}

DEFAULT_WINDOW_DAYS = 30


def _halt_dir() -> Path:
    # Same root-walk trick as the rec queue.
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "kill_switches"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "kill_switches"
        cur = cur.parent
    return Path.cwd() / "data" / "kill_switches"


@dataclass
class KillSwitchStatus:
    strategy: str
    halted: bool
    tripped_dd_pct: float
    threshold_pct: float
    n_trades_in_window: int
    reason: str = ""


def _halt_path(strategy: str) -> Path:
    d = _halt_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{strategy}.halted"


def _data_dir() -> Path:
    """Project ``data/`` dir, mirrors `_halt_dir()` resolution."""
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env)
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data"
        cur = cur.parent
    return Path.cwd() / "data"


def _resolve_paper_state_path(strategy: str) -> Path | None:
    """Map a strategy identifier to its ``data/paper_<domain>_state.json``.

    The dashboard surfaces the same underlying paper-book in three forms:
      - ``"Economics"`` / ``"Crypto"`` / ``"NHL"`` (label, capitalized;
        from ``decision_support.list_active_halts`` reading ps.label)
      - ``"paper_economics"`` / ``"paper_crypto"`` (key form used by
        ``/api/strategies`` row keys)
      - ``"economics"`` / ``"crypto"`` (raw domain form)

    All three resolve to ``data/paper_<domain>_state.json``. Returns the
    first existing match, or ``None`` if no paper-state file is found
    (in which case there's nothing to clear and the auto-halt clear path
    is a no-op).
    """
    base = _data_dir()
    s = strategy.strip()
    candidates: list[Path] = []
    # Direct: <strategy>_state.json
    candidates.append(base / f"{s}_state.json")
    # paper_<lower>_state.json — covers "Economics" → paper_economics_state.json
    candidates.append(base / f"paper_{s.lower()}_state.json")
    # If already 'paper_<x>': <strategy>_state.json (already covered above
    # but reinforces for normalized lowercase forms like 'paper_crypto').
    if not s.lower().startswith("paper_"):
        candidates.append(base / f"paper_{s}_state.json")
    seen: set[Path] = set()
    for p in candidates:
        if p in seen:
            continue
        seen.add(p)
        if p.is_file():
            return p
    return None


#: The weather books (``scripts/check_r3.py``'s ``BOOKS``, pinned to it by a test):
#: (book, ledger domain, the checkpoint its config names). :func:`clear_halt` never
#: clears a weather book's kill switch, whoever calls it (the dashboard and MCP, Slack
#: ``/sibyl resume``, ``sibyl kill-switches clear``, the halt scrubber): a daily-limit
#: trip resets through #2501's gated path, and any other weather trip or halt is an
#: operator's decision, made by hand. There is no override.
WEATHER_BOOKS: tuple[tuple[str, str, str], ...] = (
    ("paper-weather", "weather", "paper_state_weather_v2.json"),
    ("paper-weather-ensemble", "weather_ensemble", "paper_weather_ensemble_state.json"),
)
#: #2501's gated reset: it finds each book from the unit that runs it, rebases at the
#: tracker's equity, and stops and starts a unit only if it was active. It resets only
#: a ``drawdown`` / ``daily_loss`` trip after the book's day rolls; it keeps every other
#: trip for an operator and never reads a ``data/kill_switches/*.halted`` file.
WEATHER_RESET_PATH = "scripts/paper_killswitch_daily_reset.py (run it with --dry-run first)"


def _identifier_forms(name: str) -> set[str]:
    """``paper-weather-ensemble`` / ``paper_weather_ensemble_state.json`` -> its spellings."""
    s = name.strip().lower().replace("-", "_").removesuffix(".json")
    forms = {s, s.removeprefix("paper_")}
    forms |= {f.removesuffix("_state") for f in forms}
    forms |= {f.removeprefix("state_") for f in forms}
    return {f for f in forms if f}


def weather_book_for(strategy: str) -> str | None:
    """The weather book a kill-switch identifier names, or None.

    Matched on every spelling the dashboard sends (a book name, its ledger domain, the
    ``paper_<x>`` key form, the checkpoint stem, in any case and with ``-`` or ``_``)
    and, failing closed, on any identifier that says ``weather``. That second rule also
    covers every checkpoint ``_resolve_paper_state_path`` could reach for a weather
    book: it builds the file name from the identifier, so the identifier says it too.
    """
    asked = _identifier_forms(strategy)
    for book, domain, checkpoint in WEATHER_BOOKS:
        if asked & (
            _identifier_forms(book) | _identifier_forms(domain) | _identifier_forms(checkpoint)
        ):
            return book
    if any("weather" in form for form in asked):
        return "a weather book"
    return None


class WeatherClearRefused(RuntimeError):
    """:func:`clear_halt` refused a weather book; ``str(exc)`` says what to do instead."""


def weather_clear_refusal(strategy: str) -> str | None:
    """Why :func:`clear_halt` refuses ``strategy``'s kill switch, or None."""
    book = weather_book_for(strategy)
    if book is None:
        return None
    return (
        f"refused: {strategy!r} is {book if book.startswith('a ') else 'the ' + book + ' book'}, "
        "whose kill switch is never cleared by clear_halt (the dashboard, MCP, Slack and "
        "the CLI all refuse). A daily drawdown / daily-loss trip resets through #2501's "
        f"gated path, {WEATHER_RESET_PATH}; any other weather trip or halt file is an "
        "operator's decision, made by hand."
    )


class RuinClearRefused(RuntimeError):
    """:func:`clear_halt` refused a ``ruin`` latch it was not told to clear."""


def _ruin_latched(paper_state_path: Path | None) -> bool:
    """Whether the checkpoint holds a kill switch latched for ``ruin``.

    An unreadable checkpoint reads as not latched here; the clear below then fails on
    it as before, logged, without clearing anything.
    """
    from sibyl.risk.kill_switch import RUIN_REASON

    if paper_state_path is None:
        return False
    try:
        state = json.loads(paper_state_path.read_text())
    except (OSError, ValueError):
        return False
    ks = state.get("kill_switch") if isinstance(state, dict) else None
    if not isinstance(ks, dict):
        return False
    return bool(ks.get("triggered")) and ks.get("trigger_reason") == RUIN_REASON


def _ruin_refusal_text(strategy: str) -> str:
    return (
        f"refused: {strategy!r} is latched for 'ruin' (equity at or below "
        "(1 - max_ruin_loss_pct) x its [risk] bankroll). The daily reset never clears "
        "it; an operator may, with `sibyl kill-switches clear "
        f"{strategy} --ruin`, and the book's next boot re-checks its equity against "
        "the bankroll."
    )


def ruin_clear_refusal(strategy: str) -> str | None:
    """Why :func:`clear_halt` refuses ``strategy`` without ``acknowledge_ruin``, or None.

    The dashboard asks this BEFORE its clear cooldown, as it asks
    :func:`weather_clear_refusal`, so a refusal is a 409 every time and spends no rate
    limit. :func:`clear_halt` asks it again itself: it stays the choke point.
    """
    if not _ruin_latched(_resolve_paper_state_path(strategy)):
        return None
    return _ruin_refusal_text(strategy)


def is_halted(strategy: str) -> bool:
    return _halt_path(strategy).exists()


def halt_file(strategy: str, reason: str) -> None:
    payload = {
        "strategy": strategy,
        "halted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "reason": reason,
        "cleared_at": None,
    }
    # Atomic write via temp + rename. Audit 2026-05-02 (W2 HIGH + W3 HIGH +
    # W4 §3.2) flagged that the previous bare write_text was non-atomic
    # and asymmetric with clear_halt's archive-rename: a kill-switch
    # toggle race or mid-write crash could leave a torn JSON file that
    # an orchestrator reads as "halted=True but unparseable", silently
    # failing the halt enforcement. POSIX rename(2) is atomic at the
    # syscall level — the only way to guarantee a reader sees either
    # the old file in full or the new file in full, never a partial.
    target = _halt_path(strategy)
    tmp = target.with_suffix(".halted.tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(target)
    logger.warning("kill-switch tripped: %s — %s", strategy, reason)


def clear_halt(
    strategy: str, reason: str = "operator_cleared", *, acknowledge_ruin: bool = False
) -> bool:
    """Clear an active halt — handles both halt-file and auto-halt sources.

    Sibyl has two halt sources, only one of which used to be cleared here:

      1. **Halt file** at ``data/kill_switches/<strategy>.halted`` —
         written by manual halts (chat-ops ``/halt``, this module's
         ``halt_file()``). Cleared by archive-rename.
      2. **paper_state** ``kill_switch.triggered=True`` — auto-halts
         that tripped the in-memory ``KillSwitch`` (DD/loss/error count)
         and wrote back to ``data/paper_<domain>_state.json``. These
         have NO halt file. Audit 2026-05-01 caught the dashboard's
         "clear" button returning 200/cleared=false on these — the
         button looked functional but didn't reset state.

    This function now clears BOTH. Returns True if anything was cleared.

    Raises :class:`WeatherClearRefused` for a weather book (:data:`WEATHER_BOOKS`, or any
    identifier that says "weather") before touching any file: this is the one choke
    point every clear path goes through (PR-S).

    Raises :class:`RuinClearRefused`, also before touching any file, when the book's
    kill switch is latched for ``ruin`` and ``acknowledge_ruin`` is not set. Only the
    operator CLI sets it (``sibyl kill-switches clear <book> --ruin``); the dashboard,
    Slack and the stale-halt scrubber never do. A ruin clear only re-arms the latch: the
    book's next boot runs ``KillSwitch.check_ruin`` on its equity against the
    ``[risk]`` bankroll, and trips again unless the equity is back above the floor.
    """
    refusal = weather_clear_refusal(strategy)
    if refusal is not None:
        logger.warning("kill-switch clear refused: %s — %s", strategy, refusal)
        raise WeatherClearRefused(refusal)
    from sibyl.risk.kill_switch import RUIN_REASON

    paper_state_path = _resolve_paper_state_path(strategy)
    ruin = _ruin_latched(paper_state_path)
    if ruin and not acknowledge_ruin:
        why = _ruin_refusal_text(strategy)
        logger.warning("kill-switch clear refused: %s — %s", strategy, why)
        raise RuinClearRefused(why)
    cleared_anything = False
    # Set when the checkpoint turned ruin-latched between the check above and the read
    # below (a running trader's save): nothing is written, and the clear is refused.
    late_ruin = False

    # The checkpoint goes FIRST, so its ruin re-check runs before any side effect: a clear
    # refused there must not have archived the halt file already (round-3 review).
    # 1. paper_state.kill_switch.triggered (auto-halts).
    if paper_state_path is not None:
        try:
            state = json.loads(paper_state_path.read_text())
            ks = state.get("kill_switch") or {}
            if (
                bool(ks.get("triggered"))
                and ks.get("trigger_reason") == RUIN_REASON
                and not acknowledge_ruin
            ):
                late_ruin = True
            elif bool(ks.get("triggered")):
                ks["triggered"] = False
                ks["cleared_at"] = datetime.now(UTC).isoformat()
                ks["cleared_reason"] = reason
                state["kill_switch"] = ks
                # kill_switch_active is the derived field the dashboard
                # surfaces; keep it consistent.
                state["kill_switch_active"] = False
                # Atomic write — never leave a half-written paper_state
                # that a running trader process might re-read.
                tmp = paper_state_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(state, indent=2))
                tmp.replace(paper_state_path)
                cleared_anything = True
                logger.info(
                    "paper_state kill_switch cleared: %s (%s) — %s",
                    strategy,
                    paper_state_path.name,
                    reason,
                )
                if ruin:
                    logger.warning(
                        "RUIN latch cleared by operator acknowledgment: %s (%s) — %s. The "
                        "book's next boot re-checks its equity against the [risk] bankroll "
                        "and trips again unless it is back above the floor.",
                        strategy,
                        paper_state_path.name,
                        reason,
                    )
        except Exception:
            logger.warning(
                "failed to clear paper_state kill_switch for %s",
                strategy,
                exc_info=True,
            )
    if late_ruin:
        why = _ruin_refusal_text(strategy)
        logger.warning("kill-switch clear refused: %s — %s", strategy, why)
        raise RuinClearRefused(why)

    # 2. Halt file (manual halts).
    path = _halt_path(strategy)
    if path.exists():
        archived = path.parent / f"{strategy}.cleared.{int(datetime.now(UTC).timestamp())}"
        path.rename(archived)
        cleared_anything = True
        logger.info("kill-switch halt-file cleared: %s — %s", strategy, reason)

    return cleared_anything


def compute_window_dd(
    strategy: str,
    *,
    queue: RecommendationQueue | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    bankroll_usd: float = 100_000.0,
    now: datetime | None = None,
) -> tuple[float, int]:
    """Realized drawdown within the last ``window_days`` for a strategy.

    Returns (dd_pct, n_trades). DD computed on the cumulative PnL
    time-series of FILLED recs. Peak-to-trough within the window.
    """
    q = queue or RecommendationQueue()
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=window_days)
    # Filter: filled recs for this strategy within the window.
    filled: list[tuple[datetime, int]] = []
    for rec in q.current_state().values():
        if rec.strategy != strategy or rec.status != "filled":
            continue
        try:
            ts = datetime.strptime(rec.updated_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        except (ValueError, TypeError):
            continue
        if ts < cutoff:
            continue
        filled.append((ts, rec.realized_pnl_cents))
    if not filled:
        return 0.0, 0
    filled.sort(key=lambda x: x[0])

    cum = 0
    peak = 0
    worst_dd = 0.0
    for _, p in filled:
        cum += p
        peak = max(peak, cum)
        dd = (peak - cum) / (bankroll_usd * 100.0)  # cents → decimal
        worst_dd = max(worst_dd, dd)
    return worst_dd, len(filled)


def _festina_live_dd() -> tuple[float, int] | None:
    """Live festina-SLEEVE drawdown for the auto-trip, or ``None`` to SKIP this tick.

    festina is a NAV-vs-HWM equity-curve rebalancer, not a per-trade-PnL strategy,
    so :func:`compute_window_dd` (which reads RecommendationQueue *filled* recs)
    does not apply. PURE-READ the festina SLEEVE NAV — the EXACT marked equity of
    festina's OWN positions reconstructed from its fills (see
    ``sibyl.trading.festina.sleeve_nav``) — from the checkpoint the weekly
    ``festina execute --live`` writes, mark it via the local price parquet, and
    fold it through the SAME Item ② high-water-mark. NO broker call, NO write: this
    15-min backstop now depends only on the durable checkpoint + price parquet, not
    on Public API availability, and cannot race the weekly execute (the sole writer).
    Sleeve NAV (not whole-account equity) means deposits/withdrawals + non-festina
    holdings no longer false-trip the gate (ADR-020 follow-up — the prior limitation).

    Returns ``(drawdown_pct, 1)`` when the sleeve is funded + markable; ``None``
    (skip, no trip) when the sleeve is empty (pre-go-live), the checkpoint is
    absent/corrupt, a position is unmarkable, or on any error — a BACKSTOP under
    the in-process Item ② hard gate must never crash the shared check.
    """
    try:
        from sibyl.domains.equities.data.store import EquityDataStore
        from sibyl.trading.festina.live_hwm import SLEEVE_HWM_FILENAME, update_live_drawdown
        from sibyl.trading.festina.sleeve_nav import load_sleeve_nav_readonly

        res = load_sleeve_nav_readonly(store=EquityDataStore())
        if res is None or res.is_empty:
            return None  # empty/absent sleeve → skip the tick (no trip)
        # The auto-trip writes ONLY the (separate, atomic) sleeve HWM file — never
        # the sleeve PnL checkpoint (the weekly execute is its sole writer).
        dd, _hwm = update_live_drawdown(
            res.nav_cents, persist=True, filename=SLEEVE_HWM_FILENAME, basis="sleeve"
        )
        return dd, 1
    except Exception as exc:  # noqa: BLE001 — backstop must never crash check_all
        logger.warning("festina sleeve-drawdown auto-trip skipped: %s", exc)
        return None


def check_all(
    *,
    queue: RecommendationQueue | None = None,
    thresholds: dict[str, float] | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    bankroll_usd: float = 100_000.0,
) -> list[KillSwitchStatus]:
    """Run the kill-switch check for all known strategies. Trips + returns statuses."""
    thr = thresholds or DEFAULT_TRIP_THRESHOLDS
    out: list[KillSwitchStatus] = []
    for strategy, threshold in thr.items():
        # festina is NAV-vs-HWM (Item ②), not a per-trade-PnL strategy, so it
        # gets a live-equity drawdown source instead of compute_window_dd. A
        # None result (no creds / network / corrupt HWM) SKIPS festina this tick
        # — never trips, never crashes the shared check.
        if strategy == "festina":
            festina_dd = _festina_live_dd()
            if festina_dd is None:
                out.append(
                    KillSwitchStatus(
                        strategy=strategy,
                        halted=is_halted(strategy),
                        tripped_dd_pct=0.0,
                        threshold_pct=threshold,
                        n_trades_in_window=0,
                        reason="festina live NAV unavailable; skipped",
                    )
                )
                continue
            dd, n = festina_dd
        else:
            dd, n = compute_window_dd(
                strategy,
                queue=queue,
                window_days=window_days,
                bankroll_usd=bankroll_usd,
            )
        tripped = dd > threshold and n > 0
        already_halted = is_halted(strategy)
        status = KillSwitchStatus(
            strategy=strategy,
            halted=already_halted or tripped,
            tripped_dd_pct=dd,
            threshold_pct=threshold,
            n_trades_in_window=n,
        )
        if tripped and not already_halted:
            reason = (
                f"live drawdown {dd * 100:.1f}% > {threshold * 100:.0f}% (NAV vs HWM)"
                if strategy == "festina"
                else f"dd={dd * 100:.1f}% > {threshold * 100:.0f}% over {window_days}d ({n} trades)"
            )
            halt_file(strategy, reason)
            status.reason = reason
            _post_slack_alert(strategy, reason)
        elif already_halted:
            status.reason = "previously halted; awaiting operator clear"
        out.append(status)
    return out


def _post_slack_alert(strategy: str, reason: str) -> None:
    """Alert on a kill-switch trip via the severity router. Never raises.

    Routed through ``WebhookNotifier`` as ``kill_switch``/critical rather than
    the raw ``SLACK_WEBHOOK_URL`` POST this used to do. The raw path bypassed
    everything the router provides — the pages channel, the operator mention,
    the incident row/GitHub ticket — and returned SILENTLY when the env var was
    unset, so a halted live strategy could page nobody at all (sweep,
    2026-07-30). A trip is the loudest event this system has; it must not
    depend on one legacy env var.
    """
    try:
        from sibyl.monitoring.webhooks import EVENT_KILL_SWITCH, WebhookNotifier

        notifier = WebhookNotifier.from_env()
        if not getattr(notifier.config, "enabled", False):
            # A kill-switch alert that cannot be delivered is exactly the
            # silence this path exists to break — say so loudly.
            logger.error(
                "KILL-SWITCH TRIPPED for %s (%s) but NO alert channel is "
                "configured — this trip reached no one.",
                strategy,
                reason,
            )
            return
        delivered = notifier.notify_sync(
            EVENT_KILL_SWITCH,
            (
                f"KILL-SWITCH TRIPPED — {strategy}. Reason: {reason}. "
                f"Orchestrator halted; clear with: sibyl kill-switches clear {strategy}"
            ),
            details={"strategy": strategy, "reason": reason},
            severity="critical",
        )
        if not delivered:
            logger.error("kill-switch alert for %s reported NON-DELIVERY", strategy)
    except Exception as exc:  # noqa: BLE001 — alerting must never wedge the halt
        logger.warning("kill-switch alert failed: %s", exc)
