"""Scheduled scorer + STOP/GO threshold alerter for the crypto RV overlay soak.

The soak daemon (`sibyl-crypto-rv-soak.service`, `run_crypto_rv_soak.py --run`)
only ACCUMULATES the ledger; nothing surfaces its verdict. This oneshot (run
daily by `sibyl-crypto-rv-soak-score.timer`) scores the accumulated ledger,
journals the verdict, and pushes ONE Telegram alert at the decision points so
the operator never has to remember to check:

  - the moment `n` first crosses a decision milestone (100 = STOP-eligible,
    440 = GO-band entry, 1000 = GO-band top), and
  - the moment the STOP/GO verdict flips to a terminal decision.

Silent otherwise (a growing-but-CONTINUE soak pings nobody). Fail-soft: any
error journals + exits 0 so the timer never flaps to `failed`.

See docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md ("do not
deploy-and-forget"). This closes that gap.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_LEDGER = Path("data/research/crypto_rv_soak_events.jsonl")
DEFAULT_STATE = Path("data/research/crypto_rv_soak_score_state.json")
_TELEGRAM_LIB = Path("scripts/lib/telegram_notify.sh")

# n milestones worth a one-time ping: STOP becomes possible at ~100, the GO
# band is ~440-1000 (design doc §Power/N + paired_stats._STOP_MIN_N/_GO_MIN_N).
_MILESTONES = (100, 440, 1000)
_VERDICT_ICON = {"STOP": "\U0001f6d1", "GO": "✅", "CONTINUE": "\U0001f4ca"}


def decide_alert(prev: dict, *, n: int, verdict: str) -> tuple[bool, dict, str]:
    """Pure decision: given the prior alert state and the current (n, verdict),
    return (should_alert, new_state, reason).

    Fires on (a) a milestone `n` first crossed this run, or (b) the STOP/GO
    decision CHANGING from the last one we alerted on. Crucially the decision
    latch keys on ``last_decision`` (the last STOP/GO actually alerted), NOT on
    the immediately-previous verdict — so a metric hovering on a boundary
    (``STOP -> CONTINUE -> STOP``) does NOT re-fire STOP every other day, while a
    genuine ``STOP -> GO`` (or ``GO -> STOP``) flip still alerts. A soak that is
    merely growing while still CONTINUE (past no new milestone) is silent.
    """
    prev_last_decision = prev.get("last_decision")
    prev_milestones = set(prev.get("milestones", []))
    crossed = sorted(m for m in _MILESTONES if n >= m and m not in prev_milestones)
    is_decision = verdict in ("STOP", "GO")
    decision_changed = is_decision and verdict != prev_last_decision

    reasons: list[str] = []
    if crossed:
        reasons.append("crossed n>=" + ",".join(str(m) for m in crossed))
    if decision_changed:
        reasons.append(f"verdict -> {verdict}")

    should = bool(crossed) or decision_changed
    new_state = {
        "verdict": verdict,
        "n": n,
        "milestones": sorted(prev_milestones | set(crossed)),
        # CONTINUE does NOT reset the latch — only a new STOP/GO decision does.
        "last_decision": verdict if is_decision else prev_last_decision,
    }
    return should, new_state, "; ".join(reasons)


def _load_state(path: Path) -> dict:
    fresh: dict = {"verdict": None, "n": 0, "milestones": [], "last_decision": None}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return fresh
    if not isinstance(data, dict):
        return fresh
    # Coerce the one field decide_alert iterates over (set(...)) so a corrupt /
    # wrong-typed value can't raise inside decide_alert every run (which would
    # silently disable alerting while the oneshot stays green).
    if not isinstance(data.get("milestones"), list):
        data["milestones"] = []
    return data


def _write_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, path)
    except OSError:
        logger.warning("soak_score: failed to persist state %s", path, exc_info=True)


def _send_alert(subject: str, body: str) -> None:
    if (
        not os.environ.get("TELEGRAM_BOT_TOKEN")
        and not Path("/home/sibyl/.openclaw/openclaw.json").is_file()
    ):
        print(f"[soak_score] no telegram creds — would have alerted: {subject}")
        return
    if not _TELEGRAM_LIB.is_file():
        print(f"[soak_score] {_TELEGRAM_LIB} missing — would have alerted: {subject}")
        return
    # Mirror data_freshness_alert.sh: source the shared lib + telegram_notify.
    # subject/body are argv ($1/$2), never interpolated into the -c string, so
    # ledger-derived content in the body cannot inject. no-raise + timeout: a
    # delivery blip must not escape (state still advances -> no daily re-ping;
    # the every-run journal line is the backstop for a lost message).
    try:
        subprocess.run(
            [
                "bash",
                "-c",
                f'source "{_TELEGRAM_LIB}"; telegram_notify "$1" "$2"',
                "_",
                subject,
                body,
            ],
            check=False,
            timeout=30,
        )
    except Exception:  # noqa: BLE001 — delivery failure is journaled, never fatal
        logger.warning("soak_score: telegram delivery failed", exc_info=True)


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    ledger = Path(os.environ.get("SOAK_LEDGER", str(DEFAULT_LEDGER)))
    state_path = Path(os.environ.get("SOAK_SCORE_STATE", str(DEFAULT_STATE)))
    try:
        from sibyl.trading.crypto_rv_overlay.ledger import load_soak_events
        from sibyl.trading.crypto_rv_overlay.paired_stats import (
            compute_paired_comparison,
            evaluate_stop_go,
        )

        if not ledger.exists():
            print(f"[soak_score] no ledger at {ledger} yet — nothing to score")
            return 0

        result = compute_paired_comparison(load_soak_events(ledger))
        n = result.n_v18
        verdict = evaluate_stop_go(result, n=n)
        summary = (
            f"n_v18={n} n_paired={result.n_paired} verdict={verdict} "
            f"v18_mean_pnl_cents={result.v18_mean_pnl_cents:.1f} "
            f"paired_delta_cents={result.paired_mean_delta_cents} "
            f"as_rate={result.as_rate:.2%} pickoff={result.picked_off_rate:.2%}"
        )
        print(f"[soak_score] {summary}")  # journaled every run

        should, new_state, reason = decide_alert(_load_state(state_path), n=n, verdict=verdict)
        if should:
            icon = _VERDICT_ICON.get(verdict, "\U0001f4ca")
            subject = f"{icon} crypto-rv-soak: {verdict} (n={n})"
            body = (
                f"{reason}\n{summary}\n"
                "STOP n>=100 / GO n=440-1000. Flag SIBYL_CRYPTO_V18_DENSITY stays "
                "OFF until GO + operator sign-off."
            )
            _send_alert(subject, body)
            print(f"[soak_score] ALERT sent: {reason}")
        _write_state(state_path, new_state)
    except Exception:  # noqa: BLE001 — a scoring error must not flap the timer to failed
        logger.warning("soak_score: cycle failed", exc_info=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
