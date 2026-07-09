"""Weekly fill-preset calibration report (wave-3, protocol §6 — MEASURE-ONLY).

The wave-3 campaign's net-of-cost booking debits pre-registered per-side cost
presets (``spy_option`` 1.5% half-spread, ``us_equity`` 1 bp). Whether those
presets resemble reality is an empirical question the campaign must answer
WITHOUT touching the scoring rule: this script reads the placement-time NBBO
captured on every trade-log line (W1-C, #1224 + the wave-3 fallback fetch)
and appends one weekly report row per run to
``data/research/fill_calibration.jsonl``.

Pre-registered contract (docs/preregistration/2026-08-19-decision-protocol.md
§6 — read it before changing ANYTHING here):

* measure-only — nothing reads this artifact into scoring; presets stay
  frozen as scored;
* per instrument class: median observed half-spread ``(ask − bid) / 2 / mid``,
  bootstrap 95% CI, and the ratio observed/preset;
* the materiality trigger is that a class's observed median falls outside
  ``[0.75×, 1.25×]`` of its preset on TWO CONSECUTIVE weekly reports — this
  script only FLAGS (``breach: true`` + WARNING log); any preset amendment
  happens at a decision look, forward-only, per §6;
* NO minimum-sample floor (§6 specifies none — panel-reviewed): every
  non-empty class sample gets a median/CI/ratio and ``n_quotes`` lets the
  decision-look reader weigh a thin week; an EMPTY class records null. The
  report row always exists, so a starved corpus is visible, never silent.

Idempotent per ``week_ending`` (re-runs on the same date are no-ops). Runs
weekly via ``sibyl-fill-calibration.timer`` (Fri 23:05 UTC).
"""

from __future__ import annotations

import json
import logging
import random
import statistics
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.execution.strategy_cost_presets import cost_model_for
from sibyl.trading.sleeves.options_sleeve import is_option_symbol

logger = logging.getLogger("fill_calibration")

TRADE_LOG_PATH = Path("data/options_trades.jsonl")
ARTIFACT_PATH = Path("data/research/fill_calibration.jsonl")

# Pre-registered materiality band (protocol §6). FLAG-only here.
BAND_LO = 0.75
BAND_HI = 1.25

# Protocol fidelity (§6 specifies NO minimum-sample floor — panel-reviewed):
# the median/CI/ratio are computed for ANY non-empty class sample and the
# n_quotes field lets readers weigh a thin week themselves. Only n == 0
# records null (there is literally nothing to measure).
MIN_QUOTES = 1

BOOTSTRAP_RESAMPLES = 1000
# Deterministic per-week bootstrap: the report must be exactly reproducible
# at a decision look from the same corpus, but consecutive weeks must not
# share a resampling sequence (the §6 trigger is two CONSECUTIVE weekly
# breaches — a shared seed on similar samples would correlate the CIs).
BOOTSTRAP_BASE_SEED = 20260819


def most_recent_friday(today: date) -> date:
    """The timer's target day: the most recent Friday on or before ``today``.

    Anchoring the row key here means a late or manually-retried run still
    keys the SAME week — a raw run date would mislabel a Saturday retry as
    a new week and leave the Friday-ending week missing.
    """
    return today - timedelta(days=(today.weekday() - 4) % 7)


def week_seed(week_ending: str) -> int:
    """Deterministic seed derived from the base seed + the week key."""
    import hashlib

    digest = hashlib.sha256(f"{BOOTSTRAP_BASE_SEED}:{week_ending}".encode()).hexdigest()
    return int(digest[:8], 16)


def preset_half_spread_rel(instrument_class: str) -> float:
    """The frozen preset expressed as a relative half-spread.

    Derived from the SAME source the booking layer uses
    (``strategy_cost_presets.cost_model_for``) rather than re-hardcoding the
    numbers — if the preset source ever changes, this report tracks it.
    A large reference price keeps the ``max(1, …)`` integer floor negligible.
    """
    ref_cents = 1_000_000
    model = cost_model_for(instrument_class, price_cents=ref_cents)  # type: ignore[arg-type]
    return float(model.per_side_cost_cents(ref_cents)) / ref_cents


def classify_line(line: dict[str, Any]) -> str | None:
    """Instrument class of a single-leg trade-log line; None = not usable.

    Multi-leg lines are skipped: the captured NBBO is the TRADED instrument's
    book, which is ambiguous across legs of a combo (protocol §6 measures
    per-class quotes, not combo quotes).
    """
    legs = line.get("legs") or []
    if len(legs) != 1:
        return None
    symbol = str(legs[0].get("symbol") or "")
    if not symbol:
        return None
    return "spy_option" if is_option_symbol(symbol) else "us_equity"


def usable_half_spread_rel(line: dict[str, Any]) -> float | None:
    """Observed relative half-spread from a line's NBBO; None when unusable."""
    bid = line.get("bid_cents")
    ask = line.get("ask_cents")
    if not isinstance(bid, int) or not isinstance(ask, int):
        return None
    if bid <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2.0
    if mid <= 0:
        return None
    return (ask - bid) / 2.0 / mid


def bootstrap_median_ci(
    values: list[float], *, resamples: int = BOOTSTRAP_RESAMPLES, seed: int = BOOTSTRAP_BASE_SEED
) -> tuple[float, float]:
    """Percentile-bootstrap 95% CI of the median (deterministic seed)."""
    rng = random.Random(seed)
    n = len(values)
    medians = sorted(statistics.median(rng.choices(values, k=n)) for _ in range(resamples))
    lo = medians[int(0.025 * resamples)]
    hi = medians[min(resamples - 1, int(0.975 * resamples))]
    return lo, hi


def build_report(lines: list[dict[str, Any]], *, week_ending: str) -> dict[str, Any]:
    """One weekly report row over the full accrued corpus."""
    per_class_values: dict[str, list[float]] = {"spy_option": [], "us_equity": []}
    skipped_multileg = 0
    skipped_no_quote = 0
    for line in lines:
        cls = classify_line(line)
        if cls is None:
            skipped_multileg += 1
            continue
        hs = usable_half_spread_rel(line)
        if hs is None:
            skipped_no_quote += 1
            continue
        per_class_values[cls].append(hs)

    classes: dict[str, Any] = {}
    for cls, values in per_class_values.items():
        preset = preset_half_spread_rel(cls)
        entry: dict[str, Any] = {
            "n_quotes": len(values),
            "preset_half_spread_rel": round(preset, 6),
            "median_half_spread_rel": None,
            "ci95": None,
            "ratio_observed_over_preset": None,
            "breach": None,
        }
        if len(values) >= MIN_QUOTES:
            med = statistics.median(values)
            lo, hi = bootstrap_median_ci(values, seed=week_seed(week_ending))
            ratio = med / preset if preset > 0 else None
            entry.update(
                median_half_spread_rel=round(med, 6),
                ci95=[round(lo, 6), round(hi, 6)],
                ratio_observed_over_preset=round(ratio, 4) if ratio is not None else None,
                breach=bool(ratio is not None and not (BAND_LO <= ratio <= BAND_HI)),
            )
        classes[cls] = entry

    return {
        "week_ending": week_ending,
        "generated_at": datetime.now(UTC).isoformat(),
        "corpus_lines": len(lines),
        "skipped_multileg_or_malformed": skipped_multileg,
        "skipped_no_usable_quote": skipped_no_quote,
        "band": [BAND_LO, BAND_HI],
        "classes": classes,
        "measure_only": True,
    }


def existing_week_endings(artifact_path: Path) -> set[str]:
    if not artifact_path.exists():
        return set()
    weeks: set[str] = set()
    for raw in artifact_path.read_text().splitlines():
        try:
            weeks.add(str(json.loads(raw).get("week_ending")))
        except (json.JSONDecodeError, AttributeError):
            continue
    return weeks


def run(
    *,
    trade_log_path: Path = TRADE_LOG_PATH,
    artifact_path: Path = ARTIFACT_PATH,
    week_ending: str | None = None,
) -> dict[str, Any] | None:
    """Append this week's report row. Returns the row, or None when skipped."""
    if week_ending is None:
        week_ending = most_recent_friday(datetime.now(UTC).date()).isoformat()
    if week_ending in existing_week_endings(artifact_path):
        logger.info("fill-calibration: row for %s already exists — no-op", week_ending)
        return None

    lines: list[dict[str, Any]] = []
    if trade_log_path.exists():
        for raw in trade_log_path.read_text().splitlines():
            try:
                lines.append(json.loads(raw))
            except json.JSONDecodeError:
                continue

    row = build_report(lines, week_ending=week_ending)
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    with artifact_path.open("a") as fh:
        fh.write(json.dumps(row) + "\n")

    for cls, entry in row["classes"].items():
        if entry["breach"]:
            logger.warning(
                "fill-calibration: %s BREACH — observed/preset ratio %.3f outside [%s, %s] "
                "(median %.5f vs preset %.5f, n=%d). Two consecutive weekly breaches arm "
                "the protocol §6 amendment at the next decision look — presets stay "
                "frozen until then.",
                cls,
                entry["ratio_observed_over_preset"],
                BAND_LO,
                BAND_HI,
                entry["median_half_spread_rel"],
                entry["preset_half_spread_rel"],
                entry["n_quotes"],
            )
        elif entry["median_half_spread_rel"] is None:
            logger.info(
                "fill-calibration: %s below minimum sample (n=%d < %d) — recorded null",
                cls,
                entry["n_quotes"],
                MIN_QUOTES,
            )
        else:
            logger.info(
                "fill-calibration: %s ratio %.3f (n=%d) — within band",
                cls,
                entry["ratio_observed_over_preset"],
                entry["n_quotes"],
            )
    return row


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    result = run()
    if result is not None:
        print(json.dumps(result, indent=2))
    sys.exit(0)
