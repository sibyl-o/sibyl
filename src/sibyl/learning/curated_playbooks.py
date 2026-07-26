"""Curated baseline playbooks — standing how-to memory for known trip classes.

The :mod:`sibyl.learning.playbook_store` is normally populated by the weekly
synthesizer (``scripts/playbook_synthesis.py``), which distills playbooks from
*resolved* trajectories. Some failure classes have **no resolved trajectory to
distill from**: the structural mitigation has shipped but the deeper fix is an
operator-gated follow-up that can't be auto-drafted, so no "successful
resolution" ever lands. For those signatures the synthesizer can never produce a
playbook, and the kill-switch investigator keeps re-emitting
``kill_switch_no_playbook`` gap tickets for the same well-understood trip (the
``kill_switch_no_playbook`` → OPS_TICKET → dispatch loop, e.g. OPS #1956 /
crypto ``drawdown`` / trip 1050).

This module is the curated complement: human-authored baseline playbooks for
those signatures, version-controlled here and surfaced as a **fallback** by the
module-level :func:`sibyl.learning.playbook_store.lookup_by_signature` when PG
holds no distilled playbook for the signature.

Design invariants (why this is fail-soft and self-correcting):

* **No PG ``id``** — curated entries are static dicts, never inserted as rows, so
  they are never application-scored (``_record_playbook_applications`` skips an
  entry whose ``id`` is ``None``) and never auto-deprecated. A curated baseline
  documenting an *open* follow-up therefore can't drift toward the deprecation
  floor the way a real, pending-only PG row would.
* **PG wins** — the fallback fires only when PG returns nothing, so a real
  distilled playbook (once the synthesizer can make one) always takes
  precedence; the curated entry quietly steps aside.
* **Read shape matches** ``Playbook.to_dict()`` minus the id/counter columns, so
  consumers (KSI ``_render_playbooks``, conditioner ``_format_playbooks``) render
  curated entries with their existing ``.get(..., default)`` accessors.

Extend :data:`CURATED_PLAYBOOKS` when a recurring trip class is well-understood
but structurally un-distillable. Keep entries grounded in code anchors and the
matching ``memory``/runbook so the injected context stays actionable.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["CURATED_PLAYBOOKS", "curated_lookup"]


#: Curated baseline playbooks. Each entry mirrors the read shape of
#: :meth:`sibyl.learning.playbook_store.Playbook.to_dict` minus ``id`` and the
#: empirical counters (``times_applied`` / ``times_succeeded`` / ``success_score``
#: default to 0 at the render sites, which honestly reads as "no track record"
#: for a standing reference rather than "failed").
CURATED_PLAYBOOKS: tuple[dict[str, Any], ...] = (
    {
        "trigger_kind": "kill_switch",
        "signature": "drawdown",
        "domain": "crypto",
        "title": "Crypto drawdown trip — scalar-bracket ladder over-concentration",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "Recurring crypto `drawdown` kill-switch trips are almost always "
                    "scalar-bracket ladder over-concentration, NOT a kill-switch bug. The "
                    "directional strategy sizes each leg of one crypto price event "
                    "independently, so a single event (e.g. KXBTC-26JUN0508) accumulates "
                    "many positively-correlated `no`/`between` legs that mark down "
                    "together. Canonical shape (trip #382 -> OPS #1436): 6-8 legs on one "
                    "BTC/ETH event filled ~55c, marked ~6c, driving a correct ~10% "
                    "drawdown. Confirm by grouping the trip's recent fills on "
                    "scalar_bracket_event_id (sibyl.domains.shared.scalar_bracket) and "
                    "counting distinct legs per event."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Structural recurrence is already capped at the risk layer: "
                    "PositionLimits Layer 4c _check_bracket_concentration "
                    "(src/sibyl/risk/position_limits.py) enforces a per-event leg-COUNT "
                    "cap (max_same_expiry_contracts=3) AND an aggregate $-ceiling "
                    "(max_bracket_event_pct=0.10 of bankroll) on one crypto/weather "
                    "scalar-bracket event. Verify both are active for crypto. Do NOT "
                    "loosen the kill switch — the trip was correct. The remaining OPEN "
                    "lever is joint-Kelly sizing: DirectionalStrategy._compute_quantity "
                    "(src/sibyl/trading/directional.py) still sizes each bracket leg "
                    "i.i.d., so the count-cap bounds breadth but not per-leg "
                    "over-sizing. That is an operator-gated strategy change — hand off a "
                    "[needs-human] draft, do not auto-draft it blind."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single crypto event holds more than "
                    "max_same_expiry_contracts legs and that aggregate bracket "
                    "cost-basis stays under max_bracket_event_pct of bankroll. If crypto "
                    "`drawdown` trips recur despite Layer 4c, the next lever is "
                    "joint-Kelly sizing of bracket legs (treat all legs of one event as "
                    "ONE exposure unit, per the Kalshi scalar-bracket rule in "
                    ".claude/rules/kalshi-betting.md section 4), not a kill-switch "
                    "threshold change. Full lineage: project_crypto_bracket_concentration "
                    "memory."
                ),
            },
        ],
        "applies_to": {
            "reason": "drawdown",
            "domain": "crypto",
            "class": "scalar_bracket_concentration",
        },
    },
    {
        "trigger_kind": "kill_switch",
        "signature": "daily_loss",
        "domain": "crypto",
        "title": "Crypto daily_loss trip — bracket over-concentration + model miscalibration",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "A crypto `daily_loss` kill-switch trip is almost always a CORRECT "
                    "halt of a losing paper book, NOT a kill-switch bug. It fires in "
                    "KillSwitch.update_equity (src/sibyl/risk/kill_switch.py) when "
                    "daily_pnl_pct <= -effective_daily_loss_limit "
                    "(max_daily_loss_pct=0.10 default, vol-scaled) — the same threshold as "
                    "the crypto `drawdown` trip but measured on the single-day P&L axis "
                    "rather than peak-to-trough. Two structural causes drive the crypto "
                    "book negative within one session: (1) SCALAR-BRACKET LADDER "
                    "OVER-CONCENTRATION — DirectionalStrategy sizes each leg of one crypto "
                    "price event independently, so a single event (e.g. KXBTC-26JUN0508) "
                    "accumulates many positively-correlated `less`/`between`/`greater` legs "
                    "that mark down together in one day (canonical shape trip #382 -> "
                    "OPS #1436: 6-8 legs on one BTC/ETH event filled ~55c, marked ~6c). "
                    "(2) MODEL MISCALIBRATION — the crypto binary-option model emits "
                    "over-confident 0.93-0.98 `yes` calls that settle false AND unfiltered "
                    "near-0.50 trades; a cluster settling wrong on one day pushes daily PnL "
                    "below the limit (project_crypto_model_miscalibration memory). Confirm "
                    "by grouping the trip's recent_fills on scalar_bracket_event_id "
                    "(sibyl.domains.shared.scalar_bracket) and counting distinct legs per "
                    "event, and by flagging fills near prob 0.50 or over-confident wrong "
                    "settlements in the trip window."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Do NOT loosen the kill switch or raise max_daily_loss_pct — the trip "
                    "was correct. The structural mitigations already shipped: at the risk "
                    "layer, PositionLimits Layer 4c _check_bracket_concentration "
                    "(src/sibyl/risk/position_limits.py) enforces a per-event leg-COUNT cap "
                    "(max_same_expiry_contracts=3) AND an aggregate $-ceiling "
                    "(max_bracket_event_pct=0.10 of bankroll); on the model side the crypto "
                    "cohort gained a window-rebuild rolling recalibrator "
                    "(src/sibyl/domains/crypto/rolling_calibration.py) that tracks live "
                    "base-rate drift instead of averaging stale regimes. Verify Layer 4c is "
                    "active for crypto and the rolling recalibrator is being applied on the "
                    "live predict path. The remaining OPEN levers are operator-gated and "
                    "must NOT be auto-drafted blind: (a) joint-Kelly sizing of bracket legs "
                    "— DirectionalStrategy._compute_quantity (src/sibyl/trading/"
                    "directional.py) still sizes each leg i.i.d., so the count-cap bounds "
                    "breadth but not per-leg over-sizing; (b) a hard entry/abstain gate "
                    "that filters near-0.50 crypto signals before they trade. Hand both off "
                    "as a [needs-human] draft."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single crypto event holds more than "
                    "max_same_expiry_contracts legs, that aggregate bracket cost-basis "
                    "stays under max_bracket_event_pct of bankroll, and that no fills sit "
                    "at prob~=0.50. If crypto `daily_loss` recurs despite Layer 4c + the "
                    "rolling recalibrator, the next levers are joint-Kelly bracket sizing "
                    "(treat all legs of one event as ONE exposure unit, per the "
                    "scalar-bracket rule in .claude/rules/kalshi-betting.md section 4) and "
                    "a crypto entry gate — NOT a kill-switch threshold change. Full "
                    "lineage: project_crypto_bracket_concentration + "
                    "project_crypto_model_miscalibration memories."
                ),
            },
        ],
        "applies_to": {
            "reason": "daily_loss",
            "domain": "crypto",
            "class": "bracket_concentration_plus_miscalibration",
        },
    },
    {
        "trigger_kind": "kill_switch",
        "signature": "daily_loss",
        "domain": "mlb",
        "title": "MLB daily_loss trip — correlated-bet doubling + model miscalibration",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "An MLB `daily_loss` kill-switch trip is almost always a CORRECT "
                    "halt of a losing paper book, NOT a kill-switch bug. It fires in "
                    "KillSwitch.update_equity (src/sibyl/risk/kill_switch.py) when "
                    "daily_pnl_pct <= -effective_daily_loss_limit "
                    "(max_daily_loss_pct=0.10 default, vol-scaled). Two structural causes "
                    "drive the MLB book negative: (1) CORRELATED-BET DOUBLING — Kalshi "
                    "lists each game as two contracts (one per team) where `NO on A` == "
                    "`YES on B`; domains/mlb/market_scanner.py intentionally emits BOTH "
                    "sides, and MLB contract IDs lack a date field so the string-level "
                    "Layer-2 dedup (exchanges/kalshi/dedup.py) passes them through — only "
                    "the scanner-level dedupe_binary_pairs in "
                    "domains/mlb/contract_generator.generate_mlb_contracts removes the "
                    "pair. Any path that bypasses contract_generator (ad-hoc CLI, "
                    "dashboards, raw scanner) double-sizes one game -> 2x exposure that "
                    "magnifies a losing day. (2) MODEL MISCALIBRATION — the MLB model "
                    "emits empty-`side` / prob~=0.50 signals (the zero-edge cluster, "
                    "project_zero_edge_gate memory) plus over-confident wrong calls. "
                    "Confirm by grouping the trip's recent_fills on event "
                    "(contract_id.rsplit('-', 1)[0], per .claude/rules/kalshi-betting.md) "
                    "and counting >1 leg per event, and by flagging fills near prob 0.50."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Do NOT loosen the kill switch or raise max_daily_loss_pct — the trip "
                    "was correct. The structural mitigations already shipped: "
                    "scanner-level dedupe_binary_pairs in generate_mlb_contracts and the "
                    "zero-edge entry gate. First verify the losing fills actually went "
                    "through contract_generator (deduped) and not a raw scanner/CLI path; "
                    "if a bypass path doubled the bets, route it through "
                    "generate_mlb_contracts or build a BinaryPortfolio "
                    "(exchanges/kalshi/dedup.py), which makes a double-sided bet on one "
                    "event unrepresentable. The remaining OPEN levers are operator-gated "
                    "model/strategy changes that must NOT be auto-drafted blind: "
                    "(a) recalibrate the MLB model / tighten the entry gate so "
                    "empty-side prob~=0.5 signals don't trade; (b) halve Kelly sizing for "
                    "effectively-doubled sports bets per the kalshi-betting Paper Trader "
                    "Caveat. Hand those off as a [needs-human] draft."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single MLB event_ticker holds more than "
                    "one leg in the open book and that no fills sit at prob~=0.50 with an "
                    "empty `side`. If MLB `daily_loss` recurs despite scanner dedup + the "
                    "zero-edge gate, the next lever is model recalibration + halved Kelly "
                    "sizing, NOT a kill-switch threshold change. The same correlated-bet "
                    "shape applies to NHL/NFL (their scanners also emit both sides) — add "
                    "a sibling curated entry if those domains start recurring. Full "
                    "lineage: project_zero_edge_gate memory + .claude/rules/kalshi-betting.md."
                ),
            },
        ],
        "applies_to": {
            "reason": "daily_loss",
            "domain": "mlb",
            "class": "correlated_bet_doubling_plus_miscalibration",
        },
    },
    {
        "trigger_kind": "kill_switch",
        "signature": "drawdown",
        "domain": "mlb",
        "title": "MLB drawdown trip — correlated-bet doubling + model miscalibration",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "An MLB `drawdown` kill-switch trip is almost always a CORRECT "
                    "halt of a losing paper book, NOT a kill-switch bug. It fires in "
                    "KillSwitch.update_equity (src/sibyl/risk/kill_switch.py) when "
                    "drawdown_pct >= effective_drawdown_limit "
                    "(max_drawdown_pct=0.20 default, vol-scaled) — the SAME structural "
                    "causes as the MLB `daily_loss` trip, but measured peak-to-trough "
                    "from the all-time high-water mark (the peak never decays) rather "
                    "than on a single day, so it signals a SUSTAINED slide "
                    "accumulating below the HWM rather than one bad session. Two "
                    "structural causes drive the MLB book down: (1) CORRELATED-BET "
                    "DOUBLING — Kalshi lists each game as two contracts (one per team) "
                    "where `NO on A` == `YES on B`; domains/mlb/market_scanner.py "
                    "intentionally emits BOTH sides, and MLB contract IDs lack a date "
                    "field so the string-level Layer-2 dedup (exchanges/kalshi/dedup.py) "
                    "passes them through — only the scanner-level dedupe_binary_pairs in "
                    "domains/mlb/contract_generator.generate_mlb_contracts removes the "
                    "pair. Any path that bypasses contract_generator (ad-hoc CLI, "
                    "dashboards, raw scanner) double-sizes one game -> 2x exposure that "
                    "compounds a losing stretch. (2) MODEL MISCALIBRATION — the MLB "
                    "model emits empty-`side` / prob~=0.50 signals (the zero-edge "
                    "cluster, project_zero_edge_gate memory) plus over-confident wrong "
                    "calls that bleed the book below its peak. Confirm by grouping the "
                    "trip's recent_fills on event (contract_id.rsplit('-', 1)[0], per "
                    ".claude/rules/kalshi-betting.md) and counting >1 leg per event, and "
                    "by flagging fills near prob 0.50."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Do NOT loosen the kill switch or raise max_drawdown_pct — the trip "
                    "was correct. The structural mitigations already shipped: "
                    "scanner-level dedupe_binary_pairs in generate_mlb_contracts and the "
                    "zero-edge entry gate. First verify the losing fills actually went "
                    "through contract_generator (deduped) and not a raw scanner/CLI path; "
                    "if a bypass path doubled the bets, route it through "
                    "generate_mlb_contracts or build a BinaryPortfolio "
                    "(exchanges/kalshi/dedup.py), which makes a double-sided bet on one "
                    "event unrepresentable. The remaining OPEN levers are operator-gated "
                    "model/strategy changes that must NOT be auto-drafted blind: "
                    "(a) recalibrate the MLB model / tighten the entry gate so "
                    "empty-side prob~=0.5 signals don't trade; (b) halve Kelly sizing for "
                    "effectively-doubled sports bets per the kalshi-betting Paper Trader "
                    "Caveat. Hand those off as a [needs-human] draft."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single MLB event_ticker holds more than "
                    "one leg in the open book, that no fills sit at prob~=0.50 with an "
                    "empty `side`, and that the drawdown was correctly measured "
                    "peak-to-trough from the HWM (not a commingled-equity artifact). If "
                    "MLB `drawdown` recurs despite scanner dedup + the zero-edge gate, "
                    "the next lever is model recalibration + halved Kelly sizing, NOT a "
                    "kill-switch threshold change. The same correlated-bet shape applies "
                    "to NHL/NFL (their scanners also emit both sides) — add a sibling "
                    "curated entry if those domains start recurring on the drawdown axis. "
                    "Full lineage: project_zero_edge_gate memory + "
                    ".claude/rules/kalshi-betting.md."
                ),
            },
        ],
        "applies_to": {
            "reason": "drawdown",
            "domain": "mlb",
            "class": "correlated_bet_doubling_plus_miscalibration",
        },
    },
    {
        "trigger_kind": "kill_switch",
        "signature": "daily_loss",
        "domain": "nhl",
        "title": "NHL daily_loss trip — correlated-bet doubling + model miscalibration",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "An NHL `daily_loss` kill-switch trip is almost always a CORRECT "
                    "halt of a losing paper book, NOT a kill-switch bug. It fires in "
                    "KillSwitch.update_equity (src/sibyl/risk/kill_switch.py) when "
                    "daily_pnl_pct <= -effective_daily_loss_limit "
                    "(max_daily_loss_pct=0.10 default, vol-scaled). Two structural causes "
                    "drive the NHL book negative: (1) CORRELATED-BET DOUBLING — Kalshi "
                    "lists each game as two contracts (one per team) where `NO on A` == "
                    "`YES on B`; domains/nhl/market_scanner.py intentionally emits BOTH "
                    "sides. Only the scanner-level dedupe_binary_pairs in "
                    "domains/nhl/contract_generator.generate_nhl_contracts removes the "
                    "pair. Any path that bypasses contract_generator (ad-hoc CLI, "
                    "dashboards, raw scanner) double-sizes one game -> 2x exposure that "
                    "magnifies a losing day. (2) MODEL MISCALIBRATION — the NHL model "
                    "emits empty-`side` / prob~=0.50 signals (the zero-edge cluster) "
                    "plus over-confident wrong calls. Confirm by grouping the trip's "
                    "recent_fills on event and counting >1 leg per event."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Do NOT loosen the kill switch or raise max_daily_loss_pct — the trip "
                    "was correct. The structural mitigations already shipped: "
                    "scanner-level dedupe_binary_pairs in generate_nhl_contracts and the "
                    "zero-edge entry gate. First verify the losing fills actually went "
                    "through contract_generator (deduped) and not a raw scanner/CLI path. "
                    "If a bypass path doubled the bets, route it through "
                    "generate_nhl_contracts or build a BinaryPortfolio. The remaining OPEN "
                    "levers are operator-gated model/strategy changes that must NOT be "
                    "auto-drafted blind: (a) recalibrate the NHL model / tighten the entry "
                    "gate; (b) halve Kelly sizing for effectively-doubled sports bets. Hand "
                    "those off as a [needs-human] draft."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single NHL event_ticker holds more than "
                    "one leg in the open book and that no fills sit at prob~=0.50 with an "
                    "empty `side`. If NHL `daily_loss` recurs despite scanner dedup + the "
                    "zero-edge gate, the next lever is model recalibration + halved Kelly "
                    "sizing, NOT a kill-switch threshold change."
                ),
            },
        ],
        "applies_to": {
            "reason": "daily_loss",
            "domain": "nhl",
            "class": "correlated_bet_doubling_plus_miscalibration",
        },
    },
    {
        "trigger_kind": "kill_switch",
        "signature": "daily_loss",
        "domain": "nfl",
        "title": "NFL daily_loss trip — correlated-bet doubling + model miscalibration",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "An NFL `daily_loss` kill-switch trip is almost always a CORRECT "
                    "halt of a losing paper book, NOT a kill-switch bug. It fires in "
                    "KillSwitch.update_equity (src/sibyl/risk/kill_switch.py) when "
                    "daily_pnl_pct <= -effective_daily_loss_limit "
                    "(max_daily_loss_pct=0.10 default, vol-scaled). Two structural causes "
                    "drive the NFL book negative: (1) CORRELATED-BET DOUBLING — Kalshi "
                    "lists each game as two contracts (one per team) where `NO on A` == "
                    "`YES on B`; domains/nfl/market_scanner.py intentionally emits BOTH "
                    "sides. Only the scanner-level dedupe_binary_pairs in "
                    "domains/nfl/contract_generator.generate_nfl_contracts removes the "
                    "pair. Any path that bypasses contract_generator double-sizes one game "
                    "-> 2x exposure. (2) MODEL MISCALIBRATION — the NFL model emits "
                    "empty-`side` / prob~=0.50 signals plus over-confident wrong calls. "
                    "Confirm by grouping the trip's recent_fills on event and counting >1 "
                    "leg per event."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Do NOT loosen the kill switch or raise max_daily_loss_pct — the trip "
                    "was correct. The structural mitigations already shipped: "
                    "scanner-level dedupe_binary_pairs in generate_nfl_contracts and the "
                    "zero-edge entry gate. Verify the losing fills went through "
                    "contract_generator (deduped). The remaining OPEN levers are "
                    "operator-gated: (a) recalibrate the NFL model / tighten the entry "
                    "gate; (b) halve Kelly sizing. Hand those off as a [needs-human] draft."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single NFL event_ticker holds more than "
                    "one leg in the open book and that no fills sit at prob~=0.50 with an "
                    "empty `side`. If NFL `daily_loss` recurs despite scanner dedup + the "
                    "zero-edge gate, the next lever is model recalibration + halved Kelly "
                    "sizing, NOT a kill-switch threshold change."
                ),
            },
        ],
        "applies_to": {
            "reason": "daily_loss",
            "domain": "nfl",
            "class": "correlated_bet_doubling_plus_miscalibration",
        },
    },
    {
        "trigger_kind": "kill_switch",
        "signature": "drawdown",
        "domain": "equities",
        "title": "Equities drawdown trip — market-wide selloff or factor decay",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "An Equities `drawdown` kill-switch trip on the live or paper book "
                    "is typically a correct halt, NOT a kill-switch bug. Festina is a "
                    "long-only, reduce-only execution mode (ADR-002), so it is fully "
                    "exposed to broad market beta. Two structural causes drive an "
                    "Equities drawdown: (1) MARKET-WIDE SELLOFF — SPY/QQQ draws down "
                    "and drags the long-only sleeve with it. (2) FACTOR DECAY — the v7 "
                    "LightGBM factor model's Rank IC has decayed below the 0.08 threshold "
                    "for an extended period. Confirm the drawdown was correctly measured "
                    "on the isolated sleeve NAV (feat/festina: isolated live-sleeve NAV), "
                    "not commingled broker equity."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Do NOT loosen the kill switch. The trip was correct. Mitigations for "
                    "broad market beta exist: the OCaml Deep Hedger (ADR-012) can overlay "
                    "hedges, or the portfolio can retreat to a cash floor (ADR-020 Item "
                    "③). Mitigations for factor decay require a full model retrain or "
                    "v8/v9 challenger promotion. These are operator-gated decisions. Hand "
                    "off a [needs-human] draft to either un-freeze the deep hedger, raise "
                    "the cash floor, or promote a new model."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "Confirm the isolated sleeve NAV (`data/festina_sleeve_pnl.json`) "
                    "matches the realized drawdown. If trips recur, the operator must "
                    "decide between accepting the beta exposure, activating the Deep "
                    "Hedger, or halting the domain."
                ),
            },
        ],
        "applies_to": {
            "reason": "drawdown",
            "domain": "equities",
            "class": "market_selloff_or_factor_decay",
        },
    },
    {
        "trigger_kind": "kill_switch",
        "signature": "drawdown",
        "domain": "weather",
        "title": "Weather drawdown trip — threshold-ladder concentration + forecast error",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "A weather `drawdown` kill-switch trip is almost always a CORRECT "
                    "halt of a losing paper book, NOT a kill-switch bug. It fires in "
                    "KillSwitch.update_equity (src/sibyl/risk/kill_switch.py) when "
                    "drawdown_pct >= effective_drawdown_limit (max_drawdown_pct=0.20 "
                    "default, vol-scaled), measured peak-to-trough from the all-time "
                    "high-water mark (the peak never decays), so it signals a SUSTAINED "
                    "slide below the HWM. Weather Kalshi markets are scalar-bracket "
                    "THRESHOLD LADDERS, not binary games: each (city, date, metric) event "
                    "lists many strike contracts — KX{HIGH,LOW,SNOW,RAIN,WIND}-{date}-"
                    "{CITY}-T{n} — that scalar_bracket_event_id "
                    "(src/sibyl/domains/shared/scalar_bracket.py) groups under one key "
                    "(e.g. WX:DAILY_HIGH:2026-06-12:NY). Two structural causes drive the "
                    "weather book down: (1) THRESHOLD-LADDER CONCENTRATION — unlike a "
                    "crypto price event (a mutually-exclusive partition where exactly one "
                    "bracket settles YES), a weather ladder is CUMULATIVE/MONOTONE (nested "
                    "exceedance: if the high clears T80 it also cleared T75, so SEVERAL "
                    "legs settle YES together). DirectionalStrategy sizes each strike "
                    "independently, so holding multiple strikes of one (city, date) piles "
                    "POSITIVELY-correlated, same-direction exposure that all marks down "
                    "together on a busted forecast. (2) COMMON-MODE FORECAST ERROR — every "
                    "strike on one (city, date) is priced off ONE bias-corrected GFS "
                    "forecast, so a single busted or STALE forecast (GFS runs every 6h, "
                    "src/sibyl/domains/weather/data/staleness.py::is_stale; SFO is flagged "
                    "unreliable for marine-layer error; convective precip) mis-prices the "
                    "WHOLE ladder in the same direction — the weather analog of model "
                    "miscalibration. A regional cold-snap/heat-wave correlates ladders "
                    "ACROSS cities too (src/sibyl/domains/weather/spatial_correlation.py). "
                    "Confirm by grouping the trip's recent_fills on scalar_bracket_event_id "
                    "and counting distinct strikes per (city, date), and by checking "
                    "whether the driving GFS run was stale or the city marine-unreliable."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Do NOT loosen the kill switch or raise max_drawdown_pct — the trip "
                    "was correct. The structural recurrence is already capped at the risk "
                    "layer: PositionLimits Layer 4c _check_bracket_concentration "
                    "(src/sibyl/risk/position_limits.py) treats a weather threshold ladder "
                    "as ONE scalar-bracket event (via scalar_bracket_event_id) and "
                    "enforces a per-event leg-COUNT cap (max_same_expiry_contracts=3) AND "
                    "an aggregate $-ceiling (max_bracket_event_pct=0.10 of bankroll); the "
                    "per-cycle ladder_cache (src/sibyl/domains/weather/ladder_cache.py) + "
                    "WeatherPredictionModel.enforce_monotonicity (PAVA) keep the served "
                    "ladder coherent so per-strike jitter can't fabricate incoherent "
                    "edges. Verify both Layer 4c controls are active for weather. The "
                    "remaining OPEN levers are operator-gated and must NOT be auto-drafted "
                    "blind: (a) JOINT-KELLY sizing of ladder legs — "
                    "DirectionalStrategy._compute_quantity (src/sibyl/trading/"
                    "directional.py) still sizes each strike i.i.d., so the count-cap "
                    "bounds breadth but not per-leg over-sizing of one directional bet; "
                    "treat all strikes of one (city, date) as ONE exposure unit per "
                    ".claude/rules/kalshi-betting.md section 4; (b) a FORECAST-QUALITY / "
                    "STALENESS abstain gate that skips trading when the driving GFS run is "
                    "stale (staleness.is_stale) or the city is marine-unreliable (SFO); "
                    "(c) SPATIAL-correlation-aware sizing so a regional weather regime "
                    "can't concentrate across cities. Hand these off as a [needs-human] "
                    "draft."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single weather (city, date) event holds "
                    "more than max_same_expiry_contracts strikes, that aggregate ladder "
                    "cost-basis stays under max_bracket_event_pct of bankroll, and that "
                    "the drawdown was measured on the isolated paper-book NAV "
                    "peak-to-trough (not a commingled-equity artifact). If weather "
                    "`drawdown` recurs despite Layer 4c + the coherent-ladder seam, the "
                    "next levers are joint-Kelly ladder sizing (all strikes of one "
                    "(city, date) = ONE exposure unit, per the scalar-bracket rule in "
                    ".claude/rules/kalshi-betting.md section 4), a GFS-staleness abstain "
                    "gate, and spatial-correlation-aware sizing — NOT a kill-switch "
                    "threshold change. The same scalar-bracket concentration shape drives "
                    "crypto `drawdown` (a partition rather than a nested ladder); "
                    "economics releases share the scalar_bracket_event_id grouping too."
                ),
            },
        ],
        "applies_to": {
            "reason": "drawdown",
            "domain": "weather",
            "class": "threshold_ladder_concentration_plus_forecast_error",
        },
    },
    {
        "trigger_kind": "kill_switch",
        "signature": "daily_loss",
        "domain": "weather",
        "title": "Weather daily_loss trip — threshold-ladder concentration + forecast error",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "A weather `daily_loss` kill-switch trip is almost always a CORRECT "
                    "halt of a losing paper book, NOT a kill-switch bug. It fires in "
                    "KillSwitch.update_equity (src/sibyl/risk/kill_switch.py) when "
                    "daily_pnl_pct <= -effective_daily_loss_limit "
                    "(max_daily_loss_pct=0.10 default, vol-scaled) — the SAME structural "
                    "causes as the weather `drawdown` trip, but measured on the single-day "
                    "P&L axis rather than peak-to-trough from the all-time high-water mark, "
                    "so it signals ONE bad session rather than a sustained slide below the "
                    "HWM. Weather Kalshi markets are scalar-bracket THRESHOLD LADDERS, not "
                    "binary games: each (city, date, metric) event lists many strike "
                    "contracts — KX{HIGH,LOW,SNOW,RAIN,WIND}-{date}-{CITY}-T{n} — that "
                    "scalar_bracket_event_id (src/sibyl/domains/shared/scalar_bracket.py) "
                    "groups under one key (e.g. WX:DAILY_HIGH:2026-06-12:NY). Two structural "
                    "causes drive the weather book negative within one session: (1) "
                    "THRESHOLD-LADDER CONCENTRATION — unlike a crypto price event (a "
                    "mutually-exclusive partition where exactly one bracket settles YES), a "
                    "weather ladder is CUMULATIVE/MONOTONE (nested exceedance: if the high "
                    "clears T80 it also cleared T75, so SEVERAL legs settle YES together). "
                    "DirectionalStrategy sizes each strike independently, so holding "
                    "multiple strikes of one (city, date) piles POSITIVELY-correlated, "
                    "same-direction exposure that all marks down together on a busted "
                    "forecast in a single day. (2) COMMON-MODE FORECAST ERROR — every strike "
                    "on one (city, date) is priced off ONE bias-corrected GFS forecast, so a "
                    "single busted or STALE forecast (GFS runs every 6h, "
                    "src/sibyl/domains/weather/data/staleness.py::is_stale; SFO is flagged "
                    "unreliable for marine-layer error; convective precip) mis-prices the "
                    "WHOLE ladder in the same direction — the weather analog of model "
                    "miscalibration. A regional cold-snap/heat-wave correlates ladders "
                    "ACROSS cities too (src/sibyl/domains/weather/spatial_correlation.py). "
                    "Confirm by grouping the trip's recent_fills on scalar_bracket_event_id "
                    "and counting distinct strikes per (city, date), and by checking "
                    "whether the driving GFS run was stale or the city marine-unreliable."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Do NOT loosen the kill switch or raise max_daily_loss_pct — the trip "
                    "was correct. The structural recurrence is already capped at the risk "
                    "layer: PositionLimits Layer 4c _check_bracket_concentration "
                    "(src/sibyl/risk/position_limits.py) treats a weather threshold ladder "
                    "as ONE scalar-bracket event (via scalar_bracket_event_id) and "
                    "enforces a per-event leg-COUNT cap (max_same_expiry_contracts=3) AND "
                    "an aggregate $-ceiling (max_bracket_event_pct=0.10 of bankroll); the "
                    "per-cycle ladder_cache (src/sibyl/domains/weather/ladder_cache.py) + "
                    "WeatherPredictionModel.enforce_monotonicity (PAVA) keep the served "
                    "ladder coherent so per-strike jitter can't fabricate incoherent "
                    "edges. Verify both Layer 4c controls are active for weather. The "
                    "remaining OPEN levers are operator-gated and must NOT be auto-drafted "
                    "blind: (a) JOINT-KELLY sizing of ladder legs — "
                    "DirectionalStrategy._compute_quantity (src/sibyl/trading/"
                    "directional.py) still sizes each strike i.i.d., so the count-cap "
                    "bounds breadth but not per-leg over-sizing of one directional bet; "
                    "treat all strikes of one (city, date) as ONE exposure unit per "
                    ".claude/rules/kalshi-betting.md section 4; (b) a FORECAST-QUALITY / "
                    "STALENESS abstain gate that skips trading when the driving GFS run is "
                    "stale (staleness.is_stale) or the city is marine-unreliable (SFO); "
                    "(c) SPATIAL-correlation-aware sizing so a regional weather regime "
                    "can't concentrate across cities. Hand these off as a [needs-human] "
                    "draft."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single weather (city, date) event holds "
                    "more than max_same_expiry_contracts strikes, that aggregate ladder "
                    "cost-basis stays under max_bracket_event_pct of bankroll, and that "
                    "the day's loss was measured on the isolated paper-book NAV (not a "
                    "commingled-equity artifact). If weather `daily_loss` recurs despite "
                    "Layer 4c + the coherent-ladder seam, the next levers are joint-Kelly "
                    "ladder sizing (all strikes of one (city, date) = ONE exposure unit, "
                    "per the scalar-bracket rule in .claude/rules/kalshi-betting.md "
                    "section 4), a GFS-staleness abstain gate, and spatial-correlation-"
                    "aware sizing — NOT a kill-switch threshold change. This is the "
                    "single-day sibling of the weather `drawdown` trip (same root cause, "
                    "peak-to-trough axis); the same scalar-bracket concentration shape "
                    "drives crypto `daily_loss` (a partition rather than a nested ladder); "
                    "economics releases share the scalar_bracket_event_id grouping too."
                ),
            },
        ],
        "applies_to": {
            "reason": "daily_loss",
            "domain": "weather",
            "class": "threshold_ladder_concentration_plus_forecast_error",
        },
    },
)


def curated_lookup(
    trigger_kind: str,
    signature: str,
    domain: str | None = None,
    *,
    limit: int = 2,
) -> list[dict[str, Any]]:
    """Curated baseline playbooks matching a signature; ``[]`` if none.

    Mirrors the ``(trigger_kind, signature, domain)`` contract of
    :meth:`sibyl.learning.playbook_store.PlaybookStore.lookup_by_signature` so it
    can be a drop-in fallback. ``signature``/``domain`` are normalized the same
    way the kill-switch investigator builds them (lower-cased, stripped). A
    curated entry with ``domain=None`` is domain-agnostic and matches any query;
    a domain-specific entry matches only its own domain (and never an
    unknown-domain query). Returns fresh deep copies so a caller can't mutate the
    module constant. Never raises — the injection is informational, never
    load-bearing.
    """
    try:
        sig = (signature or "").strip().lower()
        if not sig or limit <= 0:
            return []
        dom = (domain or "").strip().lower() or None
        out: list[dict[str, Any]] = []
        for pb in CURATED_PLAYBOOKS:
            if pb.get("trigger_kind") != trigger_kind:
                continue
            if pb.get("signature") != sig:
                continue
            pb_dom = pb.get("domain")
            # Domain-specific curated entries match only their own domain; a
            # domain-agnostic entry (None) matches anything.
            if pb_dom is not None and pb_dom != dom:
                continue
            out.append(copy.deepcopy(pb))
            if len(out) >= limit:
                break
        return out
    except Exception:  # noqa: BLE001 — a curated fallback must never propagate.
        logger.debug(
            "curated_lookup failed kind=%r signature=%r", trigger_kind, signature, exc_info=True
        )
        return []
