"""Research scout — discovers new research sources for the registry.

Scans configured sources (ArXiv, Reddit, web pages) on a schedule and
produces a pending-items file for human review.  Does NOT auto-ingest;
the user then runs ``/research-digest ingest <url>`` on promising items.
"""

from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class SourceConfig:
    """Configuration for a single research source."""

    name: str
    type: str  # "arxiv" | "reddit" | "web" | "github" | "hackernews" | "twitter"
    access_method: str
    # "arxiv_mcp" | "webfetch_api" | "reddit_mcp" | "webfetch" | "github_mcp" | "hn_api" | ...
    domain_focus: list[str] = field(default_factory=list)
    check_interval_days: int = 30
    # Type-specific fields
    query: str = ""  # arxiv; hackernews (search keywords for filtering)
    subreddit: str = ""  # reddit
    url: str = ""  # web
    owner: str = ""  # github (repo owner)
    repo: str = ""  # github (repo name)
    hn_feed: str = "topstories"  # hackernews: topstories | newstories | beststories | showstories
    twitter_handle: str = ""  # twitter: account handle (without @)
    max_results: int = 10
    min_score: int = 0
    sort: str = "top"
    timeframe: str = "week"


@dataclass
class ScoutResult:
    """Result from scanning a single source."""

    source: str
    access_method: str
    urls: list[str] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)
    domain_focus: list[str] = field(default_factory=list)
    fetched_at: str = ""
    error: str | None = None


# ---------------------------------------------------------------------------
# Fallback chains
# ---------------------------------------------------------------------------

ACCESS_FALLBACKS: dict[str, list[str]] = {
    "arxiv_mcp": ["webfetch_api"],
    "webfetch_api": [],
    "reddit_mcp": [],
    "github_mcp": ["webfetch"],
    "hn_api": [],
    "twstalker": ["firecrawl", "brave_cache"],
    "webfetch": ["tavily_advanced", "firecrawl", "brave_cache"],
    "tavily_advanced": ["firecrawl", "brave_cache"],
    "firecrawl": ["brave_cache"],
    "brave_cache": [],
}


# ---------------------------------------------------------------------------
# Scout class
# ---------------------------------------------------------------------------


class ResearchScout:
    """Scans configured sources for new research URLs.

    Parameters
    ----------
    config_path
        Path to a TOML file with ``[[sources]]`` entries and a ``[scout]``
        section.  Defaults to ``configs/research_sources.toml``.
    """

    def __init__(self, config_path: str | Path = "configs/research_sources.toml") -> None:
        self.config_path = Path(config_path)
        self.sources: list[SourceConfig] = []
        self._scout_cfg: dict[str, Any] = {}
        self._state: dict[str, str] = {}
        self._load_config()
        self._load_state()

    # ------------------------------------------------------------------
    # Config / state management
    # ------------------------------------------------------------------

    def _load_config(self) -> None:
        """Parse the TOML config into SourceConfig objects."""
        if not self.config_path.exists():
            return
        raw = tomllib.loads(self.config_path.read_text())
        self._scout_cfg = raw.get("scout", {})
        for src in raw.get("sources", []):
            self.sources.append(
                SourceConfig(
                    name=src["name"],
                    type=src["type"],
                    access_method=src.get("access_method", "webfetch"),
                    domain_focus=src.get("domain_focus", []),
                    check_interval_days=src.get("check_interval_days", 30),
                    query=src.get("query", ""),
                    subreddit=src.get("subreddit", ""),
                    url=src.get("url", ""),
                    owner=src.get("owner", ""),
                    repo=src.get("repo", ""),
                    hn_feed=src.get("hn_feed", "topstories"),
                    twitter_handle=src.get("twitter_handle", ""),
                    max_results=src.get("max_results", 10),
                    min_score=src.get("min_score", 0),
                    sort=src.get("sort", "top"),
                    timeframe=src.get("timeframe", "week"),
                )
            )

    @property
    def state_file(self) -> Path:
        return Path(self._scout_cfg.get("state_file", "research/scout-state.json"))

    @property
    def output_file(self) -> Path:
        return Path(self._scout_cfg.get("output_file", "research/scout-pending.md"))

    def _load_state(self) -> None:
        """Load last-check timestamps from the state file."""
        if self.state_file.exists():
            self._state = json.loads(self.state_file.read_text())

    def _save_state(self) -> None:
        """Persist last-check timestamps."""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2) + "\n")
        tmp.rename(self.state_file)

    # ------------------------------------------------------------------
    # Source scheduling
    # ------------------------------------------------------------------

    def sources_due(self) -> list[SourceConfig]:
        """Return sources whose check interval has elapsed."""
        now = time.time()
        due: list[SourceConfig] = []
        for src in self.sources:
            last_str = self._state.get(src.name)
            if last_str is None:
                due.append(src)
                continue
            last_ts = datetime.fromisoformat(last_str).timestamp()
            if (now - last_ts) >= src.check_interval_days * 86400:
                due.append(src)
        return due

    # ------------------------------------------------------------------
    # Scanning dispatchers
    # ------------------------------------------------------------------

    def scan_source(self, source: SourceConfig) -> ScoutResult:
        """Scan a single source, dispatching by type."""
        handlers = {
            "arxiv": self.scan_arxiv,
            "reddit": self.scan_reddit,
            "web": self.scan_web,
            "github": self.scan_github,
            "hackernews": self.scan_hackernews,
            "twitter": self.scan_twitter,
        }
        handler = handlers.get(source.type)
        if handler is None:
            return ScoutResult(
                source=source.name,
                access_method=source.access_method,
                domain_focus=source.domain_focus,
                fetched_at=datetime.now(UTC).isoformat(),
                error=f"Unknown source type: {source.type}",
            )
        try:
            result = handler(source)
        except Exception as exc:  # noqa: BLE001
            return ScoutResult(
                source=source.name,
                access_method=source.access_method,
                domain_focus=source.domain_focus,
                fetched_at=datetime.now(UTC).isoformat(),
                error=str(exc),
            )
        # Record check time only on success
        self._state[source.name] = datetime.now(UTC).isoformat()
        return result

    def scan_arxiv(self, source: SourceConfig) -> ScoutResult:
        """Build ArXiv API URL and return it as a scannable URL.

        Actual HTTP fetching is done by the caller (CLI or slash command)
        using WebFetch or an ArXiv MCP tool.  This method constructs the
        API query URL and returns it as a result for the caller to fetch.
        """
        query_url = self.build_arxiv_query_url(source.query, source.max_results)
        return ScoutResult(
            source=source.name,
            access_method=source.access_method,
            urls=[query_url],
            titles=[f"ArXiv search: {source.query}"],
            domain_focus=source.domain_focus,
            fetched_at=datetime.now(UTC).isoformat(),
        )

    def scan_reddit(self, source: SourceConfig) -> ScoutResult:
        """Return Reddit subreddit info for the caller to fetch via MCP."""
        return ScoutResult(
            source=source.name,
            access_method="reddit_mcp",
            urls=[f"r/{source.subreddit}"],
            titles=[
                f"r/{source.subreddit} {source.sort}/{source.timeframe}"
                f" (min score {source.min_score})",
            ],
            domain_focus=source.domain_focus,
            fetched_at=datetime.now(UTC).isoformat(),
        )

    def scan_web(self, source: SourceConfig) -> ScoutResult:
        """Return the configured URL for the caller to fetch."""
        return ScoutResult(
            source=source.name,
            access_method=source.access_method,
            urls=[source.url] if source.url else [],
            titles=[f"Web: {source.name}"],
            domain_focus=source.domain_focus,
            fetched_at=datetime.now(UTC).isoformat(),
        )

    def scan_github(self, source: SourceConfig) -> ScoutResult:
        """Return GitHub repo releases URL for the caller to fetch via MCP.

        The caller uses the GitHub MCP ``list_releases`` or
        ``get_latest_release`` tool with owner/repo from the result.
        """
        if not source.owner or not source.repo:
            return ScoutResult(
                source=source.name,
                access_method=source.access_method,
                domain_focus=source.domain_focus,
                fetched_at=datetime.now(UTC).isoformat(),
                error="GitHub source requires 'owner' and 'repo' fields",
            )
        repo_url = f"https://github.com/{source.owner}/{source.repo}"
        return ScoutResult(
            source=source.name,
            access_method=source.access_method,
            urls=[repo_url],
            titles=[f"GitHub: {source.owner}/{source.repo} releases"],
            domain_focus=source.domain_focus,
            fetched_at=datetime.now(UTC).isoformat(),
        )

    def scan_hackernews(self, source: SourceConfig) -> ScoutResult:
        """Return Hacker News API URLs for the caller to fetch.

        The HN Firebase API (https://github.com/HackerNews/API) provides:
        - ``/v0/{feed}.json`` → list of story IDs
        - ``/v0/item/{id}.json`` → story details (title, url, score)

        The caller fetches the feed URL, takes the first ``max_results``
        IDs, fetches each item, and optionally filters by ``query``
        keywords and ``min_score``.
        """
        feed = source.hn_feed or "topstories"
        valid_feeds = {"topstories", "newstories", "beststories", "showstories"}
        if feed not in valid_feeds:
            return ScoutResult(
                source=source.name,
                access_method=source.access_method,
                domain_focus=source.domain_focus,
                fetched_at=datetime.now(UTC).isoformat(),
                error=f"Invalid HN feed '{feed}', must be one of {valid_feeds}",
            )
        feed_url = f"https://hacker-news.firebaseio.com/v0/{feed}.json"
        title_parts = [f"HN {feed}"]
        if source.query:
            title_parts.append(f"filter: {source.query}")
        if source.min_score:
            title_parts.append(f"min score {source.min_score}")
        return ScoutResult(
            source=source.name,
            access_method=source.access_method,
            urls=[feed_url],
            titles=[", ".join(title_parts)],
            domain_focus=source.domain_focus,
            fetched_at=datetime.now(UTC).isoformat(),
        )

    def scan_twitter(self, source: SourceConfig) -> ScoutResult:
        """Scan a Twitter account via TwStalker mirror."""
        if not source.twitter_handle:
            return ScoutResult(
                source=source.name,
                access_method=source.access_method,
                urls=[],
                titles=[],
                domain_focus=source.domain_focus,
                fetched_at=datetime.now(UTC).isoformat(),
                error="twitter source requires twitter_handle",
            )
        handle = source.twitter_handle.lstrip("@")
        return ScoutResult(
            source=source.name,
            access_method=source.access_method,
            urls=[f"https://twstalker.com/{handle}"],
            titles=[f"Twitter: @{handle}"],
            domain_focus=source.domain_focus,
            fetched_at=datetime.now(UTC).isoformat(),
        )

    def run_sweep(self) -> list[ScoutResult]:
        """Scan all due sources and save state."""
        due = self.sources_due()
        results: list[ScoutResult] = []
        for src in due:
            results.append(self.scan_source(src))
        self._save_state()
        return results

    # ------------------------------------------------------------------
    # ArXiv XML parsing
    # ------------------------------------------------------------------

    @staticmethod
    def build_arxiv_query_url(query: str, max_results: int = 10) -> str:
        """Build an ArXiv API search URL from a query string."""
        return (
            f"https://export.arxiv.org/api/query"
            f"?search_query={quote_plus(query)}"
            f"&max_results={max_results}"
            f"&sortBy=submittedDate&sortOrder=descending"
        )

    @staticmethod
    def build_arxiv_id_url(arxiv_ids: list[str]) -> str:
        """Build an ArXiv API URL for fetching specific papers by ID.

        Parameters
        ----------
        arxiv_ids
            List of ArXiv IDs, e.g. ``["1805.01104", "2305.19523"]``.
        """
        id_list = ",".join(arxiv_ids)
        return f"https://export.arxiv.org/api/query?id_list={id_list}&max_results={len(arxiv_ids)}"

    @staticmethod
    def parse_arxiv_xml(xml_text: str) -> list[dict[str, str]]:
        """Parse ArXiv Atom XML response into structured paper dicts.

        Parameters
        ----------
        xml_text
            Raw XML from the ArXiv API.

        Returns
        -------
        list[dict[str, str]]
            Each dict has keys ``title``, ``url``, ``arxiv_id``,
            ``authors``, ``summary``.
        """
        # Guard against XML bombs — ArXiv responses are typically <1 MB
        if len(xml_text) > 10 * 1024 * 1024:
            return []
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        try:
            root = ET.fromstring(xml_text)  # noqa: S314 — size-guarded above
        except ET.ParseError:
            return []
        papers: list[dict[str, str]] = []
        for entry in root.findall("atom:entry", ns):
            title_el = entry.find("atom:title", ns)
            summary_el = entry.find("atom:summary", ns)
            id_el = entry.find("atom:id", ns)
            if title_el is None or not title_el.text:
                continue
            title = " ".join(title_el.text.split())
            summary_text = summary_el.text if summary_el is not None else None
            summary = " ".join(summary_text.split()) if summary_text else ""
            url = id_el.text.strip() if id_el is not None and id_el.text else ""

            # Extract arxiv_id from URL like "http://arxiv.org/abs/1805.01104v7"
            arxiv_id = ""
            if "/abs/" in url:
                raw_id = url.rsplit("/abs/", 1)[-1]
                # Strip version suffix (v1, v7, etc.)
                arxiv_id = raw_id.split("v")[0] if "v" in raw_id else raw_id

            # Parse all authors
            authors: list[str] = []
            for author_el in entry.findall("atom:author", ns):
                name_el = author_el.find("atom:name", ns)
                if name_el is not None and name_el.text:
                    authors.append(name_el.text.strip())

            papers.append(
                {
                    "title": title,
                    "url": url,
                    "arxiv_id": arxiv_id,
                    "authors": ", ".join(authors),
                    "summary": summary,
                }
            )
        return papers

    # ------------------------------------------------------------------
    # Output formatting
    # ------------------------------------------------------------------

    def format_pending(self, results: list[ScoutResult]) -> str:
        """Format scout results as a pending-review markdown file."""
        lines = [
            "# Research Scout — Pending Review",
            "",
            f"Generated: {datetime.now(UTC).isoformat()}",
            "",
        ]
        for r in results:
            if r.error:
                lines.append(f"## {r.source} [ERROR]")
                lines.append(f"Error: {r.error}")
                lines.append("")
                continue

            domains_str = ", ".join(r.domain_focus) if r.domain_focus else "cross-domain"
            lines.append(f"## {r.source}")
            lines.append(f"**Domains**: {domains_str}")
            lines.append(f"**Access**: {r.access_method}")
            lines.append(f"**Fetched**: {r.fetched_at}")
            lines.append("")
            for url, title in zip(r.urls, r.titles):
                lines.append(f"- [{title}]({url})")
            lines.append("")

        return "\n".join(lines) + "\n"

    def write_pending(self, results: list[ScoutResult]) -> Path:
        """Write pending results to the output file and return its path."""
        content = self.format_pending(results)
        out = self.output_file
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content)
        return out
