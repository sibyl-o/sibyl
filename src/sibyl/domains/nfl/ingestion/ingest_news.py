"""NFL semantic news ingestion from ESPN RSS feeds.

Fetches team news articles, computes sentiment scores and injury mention
counts, and stores them in the semantic_news table for feature extraction.

Sources:
    - ESPN team RSS feeds (https://www.espn.com/espn/rss/nfl/news)
    - Per-team feeds via ESPN team page RSS

Usage:
    from sibyl.domains.nfl.ingestion.ingest_news import NewsIngester
    ingester = NewsIngester(db=db)
    count = await ingester.ingest_team("KC", season=2026, week=7)
    count = await ingester.backfill(season=2026)

The feeds carry only the latest articles, and nothing in an article names the week it
belongs to, so the (season, week) an article is stored under is checked against the
schedule. A week's window CLOSES at its last kickoff (``MAX(games.kickoff)``): by then
every game of the week has started, so an article published later is post-kickoff
information for all of them. ``ingest_team`` skips such articles with a warning, and
refuses outright a week the schedule cannot place; ``backfill`` stores an article under
the regular-season week whose window contains its publish time and skips the rest.
Before 2026-10-25 neither checked: devdb01's ``semantic_news`` held 66 rows stamped
season 2024 week 1 that ESPN published 2026-02-10 to 2026-02-14, 17 months after that
week's last game (``tests/fixtures/nfl_news_window/``).

The window bounds the week, not the game. An article published before the week's last
kickoff can still postdate the kickoff of a team that played earlier that week (in 2024,
508 of 544 regular-season team-games kicked off before their week's close; median gap
31.2 h), and it is stored under that week. Closing that gap needs the reader to filter on
the featurized game's own kickoff (``features/semantic_features.py``, TODOS NFL-NEWS-2).

Team matching (``_map_team_from_article``) is a raw substring test on the abbreviation
(``"ne"`` is in "new", ``"car"`` in "Cards"), so most rows it stores do not name the team
they are stored under. 10 of those 66 name it by nickname or city [UNVERIFIED in this
repo: counted in the nfl-analytics salvage on the full article text, which the fixture
omits]. The Rams are stored as ``LAR`` while ``games`` uses ``LA``. Both are open (TODOS
NFL-NEWS-1), not fixed here.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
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


# The last kickoff of one (season, week): where that week's news window closes. All
# game types, so a playoff week closes at its own last game. kickoff is TIMESTAMPTZ and
# is compared as an instant; no civil day is involved.
_WEEK_CLOSE_SQL = """
    SELECT MAX(kickoff)
    FROM games
    WHERE season = %s AND week = %s
"""

# Every regular-season week's close, for backfill. Regular season only, as before.
_SEASON_CLOSES_SQL = """
    SELECT week, MAX(kickoff)
    FROM games
    WHERE season = %s AND game_type = 'REG' AND kickoff IS NOT NULL
    GROUP BY week
    ORDER BY week
"""


def _is_instant(value: Any) -> bool:
    """A tz-aware datetime: the only kind an article's publish time can be compared with."""
    return isinstance(value, datetime) and value.utcoffset() is not None


def split_at_close(
    articles: Sequence[dict[str, Any]], closes_at: datetime
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split articles into (kept, late): late ones were published after ``closes_at``.

    An article published exactly at the close is kept. ``published_at`` must be an
    instant; ``_fetch_feed`` makes it one (feedparser's ``*_parsed`` fields are UTC, and an
    entry without a date gets the fetch time, an upper bound on its publish time, so the
    comparison stays on the safe side).
    """
    kept: list[dict[str, Any]] = []
    late: list[dict[str, Any]] = []
    for article in articles:
        (late if article["published_at"] > closes_at else kept).append(article)
    return kept, late


def week_for_publish_time(
    published_at: datetime, closes: Sequence[tuple[int, datetime]]
) -> int | None:
    """The week whose window contains ``published_at``, or None after the last close.

    ``closes`` is ``(week, last kickoff)`` per week. Week W's window runs from the close of
    the week before it (exclusive) to its own close (inclusive); the first week's window
    has no lower bound, so off-season news belongs to week 1 of the coming season.
    """
    for week, closes_at in sorted(closes, key=lambda wc: wc[1]):
        if published_at <= closes_at:
            return week
    return None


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

        Articles published after the week's last kickoff are skipped with a warning (they
        are post-kickoff news for every game of that week), so ingesting the current week
        stores everything and ingesting a past week from today's feed stores nothing. A
        week the schedule cannot place (no kickoff in ``games``) is refused before any
        fetch, because its window cannot be checked.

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

        closes_at = self._week_close(season, week)
        if closes_at is None:
            logger.warning(
                "News ingest refused for %s S%dW%d: no kickoff on the schedule for that "
                "week, so its window cannot be checked",
                team,
                season,
                week,
            )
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

        kept, late = split_at_close(all_articles, closes_at)
        if late:
            logger.warning(
                "News ingest skipped %d of %d %s articles for S%dW%d: published after the "
                "week's last kickoff %s (latest %s)",
                len(late),
                len(all_articles),
                team,
                season,
                week,
                closes_at.isoformat(),
                max(a["published_at"] for a in late).isoformat(),
            )

        rows = [self._article_to_row(a, team, season, week, game_id) for a in kept]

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

    def _week_close(self, season: int, week: int) -> datetime | None:
        """The last kickoff of (season, week), or None when the schedule cannot place it."""
        if self.db is None:
            return None
        row = self.db.fetch_one(_WEEK_CLOSE_SQL, (season, week))
        closes_at = row[0] if row else None
        return closes_at if _is_instant(closes_at) else None

    def _season_closes(self, season: int) -> list[tuple[int, datetime]]:
        """``(week, last kickoff)`` for every regular-season week of ``season``."""
        if self.db is None:
            return []
        rows = self.db.fetch_all(_SEASON_CLOSES_SQL, (season,))
        return [(int(week), closes_at) for week, closes_at in rows if _is_instant(closes_at)]

    async def backfill(
        self,
        season: int,
        *,
        weeks: list[int] | None = None,
    ) -> int:
        """Backfill news for a season using the general NFL RSS feed.

        Note: RSS feeds only contain recent articles (typically last ~50).
        This is best for the current season. A past season gets nothing: every
        article in today's feed was published after its last kickoff.

        Each article is stored under the regular-season week whose window contains
        its publish time (:func:`week_for_publish_time`). An article published after
        the season's last regular-season kickoff is skipped and counted in a warning,
        and one that belongs to a week outside ``weeks`` is skipped and counted at INFO.
        Both used to fall back to week 1, which put present-day articles into week 1 of
        any past season backfilled.

        Args:
            season: NFL season year.
            weeks: Optional specific weeks; articles that belong to any other week
                   are skipped.

        Returns:
            Total articles stored.
        """
        closes = self._season_closes(season)
        if not closes:
            logger.warning(
                "Backfill refused for season %d: no regular-season kickoff on the schedule",
                season,
            )
            return 0
        last_close = max(closes_at for _, closes_at in closes)

        # Fetch the general feed
        articles = await self._fetch_feed(ESPN_NFL_RSS)
        logger.info("Backfill: fetched %d articles from ESPN NFL RSS", len(articles))

        if not articles:
            return 0

        total = 0
        after_season = 0
        other_weeks = 0
        for article in articles:
            pub = article["published_at"]

            best_week = week_for_publish_time(pub, closes)
            if best_week is None:
                after_season += 1
                continue
            if weeks and best_week not in weeks:
                other_weeks += 1
                continue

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

        if after_season:
            logger.warning(
                "Backfill skipped %d of %d articles published after season %d's last "
                "regular-season kickoff %s",
                after_season,
                len(articles),
                season,
                last_close.isoformat(),
            )
        if other_weeks:
            logger.info(
                "Backfill skipped %d articles belonging to weeks outside %s",
                other_weeks,
                weeks,
            )
        logger.info("Backfill complete: %d articles stored for season %d", total, season)
        return total
