#!/usr/bin/env python3
"""One-off controller-supervised pull (Ruling 10 + 38 / prereg §1(b)): The Odds API
historical PASSYDS ladders at T-2h for a stride-2 sample of 2025 NFL games.

Venue reality (probed 2026-08-30): `player_pass_yds_alternate` is OVER-ONLY —
no per-line pair exists, so line-level devig is impossible. Method: fetch the
MAIN `player_pass_yds` market (two-sided) in the same 20-credit call, devig the
book's main pair per player, and scale the alternate Over ladder by
p_main_true / q_alt(nearest point to the main line) — a multiplicative
overround anchor. The vig-free p(t) is stored as an EXACT synthetic american
pair (over=american(p), under=american(1-p)) so the scorer's read-time
devig_over() reproduces p(t) identically; bookmaker is suffixed ':anchored'
to mark derivation. Rows are research inputs in our own DB, not venue quotes.

Usage: pull_2025_passyds.py [--limit N] [--cap 3000] [--stride 2]

RE-RUN CAVEATS (ARCHIVED one-off; see TODOS NFLP-12 before reuse): the resume
set is coarse — any historical row for (event_id, stat) marks the event done,
so a partial write is never completed and a zero-yield event is re-billed
every run; and --cap bounds THIS PROCESS only — the campaign ledger lives in
prereg §1(b) (2,943 of 3,000 spent as of 2026-08-30).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sibyl.db import SibylDatabase
from sibyl.domains.nfl.ingestion.odds_ingest import OddsConfig
from sibyl.domains.nfl.ingestion.odds_props import (
    BudgetExhausted,
    CreditBudget,
    OddsLine,
    american_to_prob,
    devig_over,
    enrich_lines,
    fetch_event_ids_for_date,
    fetch_event_props,
    make_odds_client,
    write_odds_lines,
)
from sibyl.domains.nfl.teams import FULL_NAME_TO_CODE, team_for_db

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
log = logging.getLogger("pull_2025_passyds")
ET = ZoneInfo("America/New_York")
STAT = "passing_yards"
MAIN, ALT = "player_pass_yds", "player_pass_yds_alternate"

_GAMES_SQL = (
    "SELECT game_id, kickoff, home_team, away_team FROM games "
    "WHERE season = 2025 AND kickoff IS NOT NULL ORDER BY kickoff"
)
_DONE_SQL = (
    "SELECT DISTINCT event_id FROM nfl_prop_odds_lines WHERE source = 'historical' AND stat = %s"
)


def _db_code(full_name: str) -> str | None:
    code = FULL_NAME_TO_CODE.get(full_name)
    return team_for_db(code) if code else None


def _american(p: float) -> int:
    """Vig-free probability -> american odds int (inverse of american_to_prob)."""
    p = min(max(p, 0.005), 0.995)
    return -round(100.0 * p / (1.0 - p)) if p >= 0.5 else round(100.0 * (1.0 - p) / p)


def anchored_lines(payload: dict, *, captured_at) -> tuple[list[OddsLine], dict]:
    """Per book: devig the main pair per player, scale the alt Over ladder."""
    out: list[OddsLine] = []
    census: dict[str, Any] = {
        "books": 0,
        "players_no_main_pair": 0,
        "players_no_anchor_point": 0,
        "ladders": 0,
        "lines": 0,
        "anchor_factors": [],
    }
    for bk in payload.get("bookmakers", []):
        census["books"] += 1
        mains: dict[str, dict[str, tuple[float, int]]] = {}
        alts: dict[str, list[tuple[float, int]]] = {}
        for mk in bk.get("markets", []):
            for o in mk.get("outcomes", []):
                player, point = o.get("description"), o.get("point")
                if player is None or point is None:
                    continue
                if mk.get("key") == MAIN:
                    mains.setdefault(str(player), {})[str(o.get("name"))] = (
                        float(point),
                        int(o["price"]),
                    )
                elif mk.get("key") == ALT and str(o.get("name")) == "Over":
                    alts.setdefault(str(player), []).append((float(point), int(o["price"])))
        for player, ladder in alts.items():
            sides = mains.get(player)
            if not sides or "Over" not in sides or "Under" not in sides:
                census["players_no_main_pair"] += 1
                continue
            (l0, over_px), (_, under_px) = sides["Over"], sides["Under"]
            p0 = devig_over(over_px, under_px)
            anchor = min(ladder, key=lambda t: abs(t[0] - l0))
            if abs(anchor[0] - l0) > 25.0:  # no alt point near the main line
                census["players_no_anchor_point"] += 1
                continue
            f = p0 / american_to_prob(anchor[1])
            census["anchor_factors"].append(round(f, 4))
            census["ladders"] += 1
            for point, px in sorted(ladder):
                p = min(max(american_to_prob(px) * f, 0.005), 0.995)
                out.append(
                    OddsLine(
                        captured_at,
                        str(payload.get("id", "")),
                        player,
                        STAT,
                        f"{bk.get('key', '')}:anchored",
                        point,
                        _american(p),
                        _american(1.0 - p),
                        "historical",
                    )
                )
    census["lines"] = len(out)
    return out, census


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--cap", type=int, default=3000)
    ap.add_argument("--stride", type=int, default=2)
    args = ap.parse_args()

    db = SibylDatabase.from_env()
    cfg = OddsConfig.from_env()
    assert cfg.api_key, "ODDS_API_KEY not set"
    games = db.fetch_all_dicts(_GAMES_SQL)[:: args.stride]
    done = {r["event_id"] for r in db.fetch_all_dicts(_DONE_SQL, (STAT,))}
    log.info(
        "sampled_games=%d (stride %d) done_events=%d cap=%d",
        len(games),
        args.stride,
        len(done),
        args.cap,
    )

    client = make_odds_client()
    budget = CreditBudget(hard_cap=args.cap)
    stats = {
        "pulled": 0,
        "skipped_done": 0,
        "no_event_match": 0,
        "lines": 0,
        "ladders": 0,
        "no_main_pair": 0,
        "date_calls": 0,
    }
    factors: list[float] = []
    events_by_date: dict[str, list[dict]] = {}
    try:
        r = await client.get(f"{cfg.base_url}/sports/", params={"apiKey": cfg.api_key})
        rem = r.headers.get("x-requests-remaining")
        budget.initial_remaining = int(rem) + budget.spent if rem else None
        log.info("remaining at start: %s", rem)
        n = 0
        for g in games:
            if args.limit and n >= args.limit:
                break
            kick = g["kickoff"]
            snap = (kick - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            date_key = kick.astimezone(ET).strftime("%Y-%m-%d")
            if date_key not in events_by_date:
                budget.charge(1)
                stats["date_calls"] += 1
                events_by_date[date_key] = await fetch_event_ids_for_date(client, cfg, snap)
            ev = next(
                (
                    e
                    for e in events_by_date[date_key]
                    if _db_code(str(e.get("home_team", ""))) == g["home_team"]
                    and _db_code(str(e.get("away_team", ""))) == g["away_team"]
                ),
                None,
            )
            if ev is None:
                stats["no_event_match"] += 1
                log.warning("no Odds-API event for %s", g["game_id"])
                continue
            if str(ev["id"]) in done:
                stats["skipped_done"] += 1
                continue
            payload = await fetch_event_props(
                client, cfg, str(ev["id"]), markets=(MAIN, ALT), budget=budget, date=snap
            )
            rows, census = anchored_lines(payload, captured_at=kick - timedelta(hours=2))
            rows = enrich_lines(rows, event=payload, db=db, season=2025)
            wrote = write_odds_lines(db, rows)
            stats["pulled"] += 1
            stats["lines"] += wrote
            stats["ladders"] += census["ladders"]
            stats["no_main_pair"] += census["players_no_main_pair"]
            factors.extend(census["anchor_factors"])
            n += 1
            log.info(
                "%s: ladders=%d lines=%d (spent=%d)",
                g["game_id"],
                census["ladders"],
                wrote,
                budget.spent,
            )
    except BudgetExhausted as exc:
        log.error("STOP: %s", exc)
    finally:
        await client.aclose()
    if factors:
        factors.sort()
        log.info(
            "anchor factor median=%.4f p10=%.4f p90=%.4f n=%d",
            factors[len(factors) // 2],
            factors[len(factors) // 10],
            factors[(len(factors) * 9) // 10],
            len(factors),
        )
    log.info("DONE stats=%s spent=%d", stats, budget.spent)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
