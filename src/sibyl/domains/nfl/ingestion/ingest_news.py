"""NFL semantic news ingestion from ESPN RSS feeds.

Fetches team news articles, computes sentiment scores and injury mention
counts, and stores them in the semantic_news table for feature extraction.

Sources:
    - ESPN team RSS feeds (https://www.espn.com/espn/rss/nfl/news)
    - Per-team feeds via ESPN team page RSS

Usage:
    from sibyl.domains.nfl.ingestion.ingest_news import NewsIngester
    ingester = NewsIngester(db=db)
    count = await ingester.ingest_current(team="KC", season=2024, week=10)
    count = await ingester.backfill(season=2024)
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

import feedparser
import httpx
from textblob import TextBlob

logger = logging.getLogger(__name__)

# ESPN RSS feeds — general NFL + per-team
ESPN_NFL_RSS = "https://www.espn.com/espn/rss/nfl/news"

# NFL team abbreviations → ESPN team page slugs
TEAM_ESPN_SLUGS: dict[str, str] = {
    "ARI": "arizona-cardinals",
    "ATL": "atlanta-falcons",
    "BAL": "baltimore-ravens",
    "BUF": "buffalo-bills",
    "CAR": "carolina-panthers",
    "CHI": "chicago-bears",
    "CIN": "cincinnati-bengals",
    "CLE": "cleveland-browns",
    "DAL": "dallas-cowboys",
    "DEN": "denver-broncos",
    "DET": "detroit-lions",
    "GB": "green-bay-packers",
    "HOU": "houston-texans",
    "IND": "indianapolis-colts",
    "JAX": "jacksonville-jaguars",
    "KC": "kansas-city-chiefs",
    "LV": "las-vegas-raiders",
    "LAC": "los-angeles-chargers",
    "LAR": "los-angeles-rams",
    "MIA": "miami-dolphins",
    "MIN": "minnesota-vikings",
    "NE": "new-england-patriots",
    "NO": "new-orleans-saints",
    "NYG": "new-york-giants",
    "NYJ": "new-york-jets",
    "PHI": "philadelphia-eagles",
    "PIT": "pittsburgh-steelers",
    "SF": "san-francisco-49ers",
    "SEA": "seattle-seahawks",
    "TB": "tampa-bay-buccaneers",
    "TEN": "tennessee-titans",
    "WAS": "washington-commanders",
}

# Injury keyword patterns (matches semantic_features.py heuristics)
INJURY_PATTERN = re.compile(
    r"\b(injur|hurt|concussion|acl|mcl|hamstring|ankle|knee|shoulder|"
    r"questionable|doubtful|ruled out|ir\b|injured reserve|torn|fracture|"
    r"sprain|strain|surgery|rehab|limited|DNP|did not practice)\b",
    re.IGNORECASE,
)


def compute_sentiment(text: str) -> float:
    """Compute sentiment polarity using TextBlob.

    Returns a float in [-1.0, 1.0] where negative is bearish and positive
    is bullish.
    """
    blob = TextBlob(text)
    return float(round(blob.sentiment.polarity, 4))


def count_injury_mentions(text: str) -> int:
    """Count injury-related keyword matches in text."""
    return len(INJURY_PATTERN.findall(text))


class NewsIngester:
    """Fetch NFL news from ESPN RSS and store in semantic_news."""

    def __init__(self, db: Any = None, timeout: float = 30.0) -> None:
        self.db = db
        self._client: httpx.AsyncClient | None = None
        self.timeout = timeout

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={"User-Agent": "Sibyl-NFL/1.0"},
                timeout=httpx.Timeout(self.timeout),
                follow_redirects=True,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _fetch_feed(self, url: str) -> list[dict[str, Any]]:
        """Fetch and parse an RSS feed, returning article dicts."""
        client = await self._get_client()
        try:
            response = await client.get(url)
            response.raise_for_status()
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            logger.warning("Error fetching RSS feed %s: %s", url, exc)
            return []

        feed = feedparser.parse(response.text)
        articles = []

        for entry in feed.get("entries", []):
            published = entry.get("published_parsed")
            if published:
                pub_dt = datetime(
                    published[0],
                    published[1],
                    published[2],
                    published[3],
                    published[4],
                    published[5],
                    tzinfo=UTC,
                )
            else:
                pub_dt = datetime.now(UTC)

            headline = entry.get("title", "")
            # RSS summary is often HTML; strip tags for plain text
            body = re.sub(r"<[^>]+>", "", entry.get("summary", ""))

            articles.append(
                {
                    "headline": headline,
                    "body": body,
                    "published_at": pub_dt,
                    "source": "espn",
                    "link": entry.get("link", ""),
                }
            )

        return articles

    def _map_team_from_article(
        self,
        headline: str,
        body: str,
        target_team: str | None = None,
    ) -> str | None:
        """Determine which NFL team an article is about.

        If target_team is specified, only returns that team if it's mentioned.
        Otherwise returns the first matching team.
        """
        text = f"{headline} {body}".lower()

        # Build reverse lookup: full name parts → abbreviation
        for abbrev, slug in TEAM_ESPN_SLUGS.items():
            team_words = slug.replace("-", " ")
            # Check abbreviation or full slug name
            if abbrev.lower() in text or team_words in text:
                if target_team is None or abbrev == target_team:
                    return abbrev

        return None

    def _article_to_row(
        self,
        article: dict[str, Any],
        team: str,
        season: int,
        week: int,
        game_id: str | None = None,
    ) -> dict[str, Any]:
        """Convert an article dict to a semantic_news row."""
        combined_text = f"{article['headline']} {article['body']}"
        return {
            "game_id": game_id,
            "team": team,
            "season": season,
            "week": week,
            "headline": article["headline"][:500],
            "body": article["body"][:2000],
            "source": article.get("source", "espn"),
            "published_at": article["published_at"],
            "sentiment_score": compute_sentiment(combined_text),
            "injury_mentions": count_injury_mentions(combined_text),
        }

    def _store_rows(self, rows: list[dict[str, Any]]) -> int:
        """Insert rows into semantic_news, skipping duplicates."""
        if self.db is None or not rows:
            return 0

        query = """
            INSERT INTO semantic_news (
                game_id, team, season, week, headline, body,
                source, published_at, sentiment_score, injury_mentions
            ) VALUES (
                %(game_id)s, %(team)s, %(season)s, %(week)s,
                %(headline)s, %(body)s, %(source)s, %(published_at)s,
                %(sentiment_score)s, %(injury_mentions)s
            )
            ON CONFLICT (team, season, week, headline) DO NOTHING
        """
        stored = 0
        for row in rows:
            try:
                self.db.execute(query, row)
                stored += 1
            except Exception:
                logger.debug("Skipping duplicate news row", exc_info=True)

        return stored

    async def ingest_team(
        self,
        team: str,
        season: int,
        week: int,
        *,
        game_id: str | None = None,
    ) -> int:
        """Fetch and store news for a specific team and week.

        Args:
            team: NFL team abbreviation (e.g., 'KC')
            season: Season year
            week: Week number
            game_id: Optional game_id to associate

        Returns:
            Number of articles stored.
        """
        slug = TEAM_ESPN_SLUGS.get(team)
        if not slug:
            logger.warning("Unknown team abbreviation: %s", team)
            return 0

        # Fetch general NFL feed + team-specific page
        urls = [
            ESPN_NFL_RSS,
            f"https://www.espn.com/blog/nflnation/tag/_/name/{slug}",
        ]

        all_articles: list[dict[str, Any]] = []
        for url in urls:
            articles = await self._fetch_feed(url)
            for article in articles:
                if self._map_team_from_article(
                    article["headline"],
                    article["body"],
                    target_team=team,
                ):
                    all_articles.append(article)

        rows = [self._article_to_row(a, team, season, week, game_id) for a in all_articles]

        stored = self._store_rows(rows)
        logger.info(
            "News ingest: %d articles found, %d stored for %s S%dW%d",
            len(all_articles),
            stored,
            team,
            season,
            week,
        )
        return stored

    async def ingest_all_teams(self, season: int, week: int) -> int:
        """Fetch news for all 32 NFL teams for a given week."""
        total = 0
        for team in TEAM_ESPN_SLUGS:
            count = await self.ingest_team(team, season, week)
            total += count
        return total

    async def backfill(
        self,
        season: int,
        *,
        weeks: list[int] | None = None,
    ) -> int:
        """Backfill news for a season using the general NFL RSS feed.

        Note: RSS feeds only contain recent articles (typically last ~50).
        This is best for the current or very recent season. For historical
        seasons, articles will be sparse.

        Args:
            season: NFL season year.
            weeks: Optional specific weeks. If None, fetches available articles
                   and assigns to the nearest week based on published date.

        Returns:
            Total articles stored.
        """
        # Fetch the general feed
        articles = await self._fetch_feed(ESPN_NFL_RSS)
        logger.info("Backfill: fetched %d articles from ESPN NFL RSS", len(articles))

        if not articles:
            return 0

        # Get the season schedule to map dates → weeks
        week_dates: dict[int, tuple[datetime, datetime]] = {}
        if self.db is not None:
            schedule = self.db.fetch_all(
                """
                SELECT week,
                       MIN(kickoff::date) as start_date,
                       MAX(kickoff::date) as end_date
                FROM games
                WHERE season = %s AND game_type = 'REG'
                GROUP BY week ORDER BY week
                """,
                (season,),
            )
            for row in schedule:
                week_num = row[0]
                start = datetime.strptime(str(row[1]), "%Y-%m-%d").replace(
                    tzinfo=UTC,
                )
                end = datetime.strptime(str(row[2]), "%Y-%m-%d").replace(
                    tzinfo=UTC,
                )
                week_dates[week_num] = (start, end)

        total = 0
        for article in articles:
            pub = article["published_at"]

            # Find the best matching week
            best_week = 1
            for wk, (start, end) in week_dates.items():
                if weeks and wk not in weeks:
                    continue
                # Article published within the game week window (±3 days)
                from datetime import timedelta

                if start - timedelta(days=3) <= pub <= end + timedelta(days=1):
                    best_week = wk
                    break

            # Try to map to a team
            team = self._map_team_from_article(
                article["headline"],
                article["body"],
            )
            if team is None:
                continue

            row = self._article_to_row(article, team, season, best_week)
            stored = self._store_rows([row])
            total += stored

        logger.info("Backfill complete: %d articles stored for season %d", total, season)
        return total
