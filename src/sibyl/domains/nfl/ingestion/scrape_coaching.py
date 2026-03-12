"""Scrape OC/DC coaching staff from Pro Football Reference.

Adapted from nfl-analytics/scripts/scrape_coaching_data.py.
Merges OC/DC data into existing coaching_staff rows (which have HC
data from the nflreadr-based ingest_coaching.R script).

Usage:
    # As a module (from CLI)
    sibyl ingest nfl coaching-staff --start-season 2018 --end-season 2024

    # Standalone
    python scrape_coaching.py --start-season 2018 --end-season 2024
"""

from __future__ import annotations

import argparse
import logging
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# PFR team abbreviations → standard NFL abbreviations
PFR_TO_NFL = {
    "crd": "ARI",
    "atl": "ATL",
    "rav": "BAL",
    "buf": "BUF",
    "car": "CAR",
    "chi": "CHI",
    "cin": "CIN",
    "cle": "CLE",
    "dal": "DAL",
    "den": "DEN",
    "det": "DET",
    "gnb": "GB",
    "htx": "HOU",
    "clt": "IND",
    "jax": "JAX",
    "kan": "KC",
    "sdg": "LAC",
    "ram": "LAR",
    "mia": "MIA",
    "min": "MIN",
    "nwe": "NE",
    "nor": "NO",
    "nyg": "NYG",
    "nyj": "NYJ",
    "rai": "LV",
    "phi": "PHI",
    "pit": "PIT",
    "sfo": "SF",
    "sea": "SEA",
    "tam": "TB",
    "oti": "TEN",
    "was": "WAS",
}

PFR_TEAMS = list(PFR_TO_NFL.keys())


class CoachingScraper:
    """Scrape OC/DC coaching staff from Pro Football Reference."""

    def __init__(self, delay: float = 3.0) -> None:
        self.base_url = "https://www.pro-football-reference.com"
        self.delay = delay
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
            }
        )

    def scrape_team_season(
        self,
        pfr_team: str,
        season: int,
        retries: int = 2,
    ) -> dict[str, Any] | None:
        """Scrape coaching staff for a single team-season."""
        url = f"{self.base_url}/teams/{pfr_team}/{season}.htm"
        nfl_team = PFR_TO_NFL[pfr_team]

        for attempt in range(retries + 1):
            try:
                resp = self.session.get(url, timeout=10)
                resp.raise_for_status()
                soup = BeautifulSoup(resp.content, "html.parser")

                coaches_div = soup.find("div", id="all_coaches") or soup.find("div", id="coaches")
                if not coaches_div:
                    heading = soup.find("h2", string=lambda s: s and "Coaches" in s)
                    if heading:
                        coaches_div = heading.find_next("div")

                if not coaches_div:
                    logger.warning("No coaches section for %s %d", nfl_team, season)
                    return None

                text = coaches_div.get_text(separator="\n", strip=True)

                result = {
                    "team": nfl_team,
                    "season": season,
                    "head_coach": self._extract_coach(text, "Head Coach"),
                    "offensive_coordinator": self._extract_coach(text, "Offensive Coordinator"),
                    "defensive_coordinator": self._extract_coach(text, "Defensive Coordinator"),
                    "special_teams_coordinator": self._extract_coach(
                        text,
                        "Special Teams Coordinator",
                    ),
                }

                logger.info(
                    "%s %d: HC=%s OC=%s DC=%s",
                    nfl_team,
                    season,
                    result["head_coach"],
                    result["offensive_coordinator"],
                    result["defensive_coordinator"],
                )

                time.sleep(self.delay)
                return result

            except requests.exceptions.RequestException as e:
                logger.warning(
                    "Request failed %s %d (attempt %d): %s",
                    nfl_team,
                    season,
                    attempt + 1,
                    e,
                )
                if attempt < retries:
                    time.sleep(5)
                else:
                    return None
            except Exception as e:
                logger.error("Unexpected error %s %d: %s", nfl_team, season, e)
                return None

        return None

    def _extract_coach(self, text: str, position: str) -> str | None:
        """Extract coach name from coaching section text."""
        lines = text.split("\n")
        for i, line in enumerate(lines):
            if position in line and i + 1 < len(lines):
                name = lines[i + 1].strip().split("(")[0].strip()
                if name and not any(
                    kw in name.lower() for kw in ("coordinator", "coach", "assistant", "director")
                ):
                    return name
        return None

    def scrape_all(
        self,
        start_season: int,
        end_season: int,
    ) -> list[dict[str, Any]]:
        """Scrape coaching data for all 32 teams across a season range."""
        results = []
        total = len(PFR_TEAMS) * (end_season - start_season + 1)
        done = 0

        for season in range(start_season, end_season + 1):
            for pfr_team in PFR_TEAMS:
                data = self.scrape_team_season(pfr_team, season)
                if data:
                    results.append(data)
                done += 1
                if done % 32 == 0:
                    logger.info("Progress: %d/%d (%.0f%%)", done, total, 100 * done / total)

        return results


def load_into_db(records: list[dict[str, Any]], db: Any) -> int:
    """Merge OC/DC data into existing coaching_staff rows.

    Uses ON CONFLICT to update only the OC/DC/STC columns,
    preserving HC data already loaded from nflreadr.
    """
    stored = 0
    for rec in records:
        query = """
            INSERT INTO coaching_staff (team, season, week,
                head_coach, offensive_coordinator, defensive_coordinator,
                special_teams_coordinator, updated_at)
            VALUES (%(team)s, %(season)s, NULL,
                %(head_coach)s, %(offensive_coordinator)s, %(defensive_coordinator)s,
                %(special_teams_coordinator)s, NOW())
            ON CONFLICT (team, season) WHERE week IS NULL
            DO UPDATE SET
                offensive_coordinator = COALESCE(
                    EXCLUDED.offensive_coordinator,
                    coaching_staff.offensive_coordinator),
                defensive_coordinator = COALESCE(
                    EXCLUDED.defensive_coordinator,
                    coaching_staff.defensive_coordinator),
                special_teams_coordinator = COALESCE(
                    EXCLUDED.special_teams_coordinator,
                    coaching_staff.special_teams_coordinator),
                head_coach = COALESCE(coaching_staff.head_coach, EXCLUDED.head_coach),
                updated_at = NOW()
        """
        try:
            db.execute(query, rec)
            stored += 1
        except Exception:
            logger.exception(
                "Error upserting coaching for %s %d",
                rec.get("team"),
                rec.get("season"),
            )

    return stored


def main() -> None:
    """CLI entry point for standalone execution."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    parser = argparse.ArgumentParser(description="Scrape NFL coaching staff from PFR")
    parser.add_argument("--start-season", type=int, default=2018)
    parser.add_argument("--end-season", type=int, default=2024)
    parser.add_argument("--output-csv", type=str, default=None, help="Save to CSV instead of DB")
    args = parser.parse_args()

    scraper = CoachingScraper()
    records = scraper.scrape_all(args.start_season, args.end_season)

    if args.output_csv:
        import pandas as pd

        df = pd.DataFrame(records)
        df.to_csv(args.output_csv, index=False)
        logger.info("Saved %d records to %s", len(records), args.output_csv)
    else:
        from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

        db = NFLDatabase(NFLDatabaseConfig.from_env())
        try:
            stored = load_into_db(records, db)
            logger.info("Stored %d coaching records", stored)
        finally:
            db.close()


if __name__ == "__main__":
    main()
