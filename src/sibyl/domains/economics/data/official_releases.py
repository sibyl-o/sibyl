"""Validated original BLS CPI releases and dated FOMC policy statements.

Unsupported wording, corrected releases and transport failures return unknown.
No effective-rate or revised-index fallback is a settlement observation. The
cache is process-local unless an archive directory is supplied. The settlement
factory opts into durable original-source admission; misses remain retryable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import httpx

from sibyl.civil import Basis
from sibyl.domains.economics.targets import CPI_MOM_TARGET, FED_DELTA_TARGET

logger = logging.getLogger(__name__)
_CPI_INDEX = "https://www.bls.gov/bls/news-release/cpi.htm"
_CPI_URL = re.compile(
    r"https://www\.bls\.gov/news\.release/archives/cpi_(\d{2})(\d{2})(\d{4})\.htm"
)
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


@dataclass(frozen=True)
class CPIRelease:
    year: int
    month: int
    value: float
    published_at: datetime
    source_url: str
    content_sha256: str
    source_html: str = field(default="", repr=False)
    target_contract: str = field(default=CPI_MOM_TARGET, init=False)


@dataclass(frozen=True)
class FedDecisionRelease:
    meeting_date: date
    delta_bps: int
    published_at: datetime
    source_url: str
    content_sha256: str
    source_html: str = field(default="", repr=False)
    target_contract: str = field(default=FED_DELTA_TARGET, init=False)


class _Page(HTMLParser):
    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.hidden = 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag == "a":
            self.links.extend(value for name, value in attrs if name == "href" and value)

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    @property
    def text(self):
        return " ".join(" ".join(self.parts).split()).replace("−", "-").replace("–", "-")


def _publication(day: date, hour: int, minute: int = 0) -> datetime:
    # BLS and FOMC publish at US Eastern wall-clock times, including DST.
    return datetime(
        day.year, day.month, day.day, hour, minute, tzinfo=Basis.KALSHI_ET.zone
    ).astimezone(UTC)


def _contains_day(text: str, day: date) -> bool:
    return bool(re.search(rf"\b{_MONTHS[day.month - 1]}\s+0?{day.day},\s+{day.year}\b", text, re.I))


def _fed_url(meeting: date) -> str:
    # The operational FOMC calendar supplies an Eastern meeting date, not an
    # instant to truncate. Refuse datetimes so callers must name their basis.
    if not isinstance(meeting, date) or isinstance(meeting, datetime):
        raise ValueError("FOMC lookup requires a calendar date, not an instant")
    stamp = f"{meeting.year:04d}{meeting.month:02d}{meeting.day:02d}"
    return f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{stamp}a.htm"


def parse_cpi_release(html: str, source_url: str, year: int, month: int) -> CPIRelease | None:
    """Read only the signed one-month headline from the requested original release."""
    match = _CPI_URL.fullmatch(source_url)
    if match is None or not 1 <= month <= 12:
        return None
    try:
        day = date(int(match[3]), int(match[1]), int(match[2]))
    except ValueError:
        return None
    # Ordinary monthly releases only. Delayed/contingency contracts require
    # explicit resolution evidence and are not inferred from a different print.
    next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    if (day.year, day.month) != next_month:
        return None
    text = _Page(html).text
    if re.search(r"\b(corrected|correction|reissued)\b", text, re.I):
        return None
    if not _contains_day(text, day) or not re.search(r"8:30\s+a\.m\.\s+\(E[DS]?T\)", text):
        return None
    headings = re.findall(r"CONSUMER PRICE INDEX\s*-\s*([A-Z]+)\s+(\d{4})", text, re.I)
    if len(headings) != 1 or (headings[0][0].upper(), int(headings[0][1])) != (
        _MONTHS[month - 1].upper(),
        year,
    ):
        return None
    headlines = re.findall(
        r"The Consumer Price Index for All Urban Consumers \(CPI-U\)\s+"
        r"(?:(increased|rose|decreased|declined|fell)\s+(\d+\.\d)\s+percent|was (unchanged))"
        r"\s+(?:on a seasonally adjusted basis in\s+([A-Za-z]+)|"
        r"in\s+([A-Za-z]+),?\s+on a seasonally adjusted basis)",
        text,
        re.I,
    )
    if len(headlines) != 1:
        return None
    action, number, unchanged, month_before, month_after = headlines[0]
    reference_month = month_before or month_after
    if reference_month.lower() != _MONTHS[month - 1].lower():
        return None
    value = 0.0 if unchanged else float(number)
    if action.lower() in {"decreased", "declined", "fell"}:
        value = -value
    return CPIRelease(
        year,
        month,
        value,
        _publication(day, 8, 30),
        source_url,
        hashlib.sha256(html.encode()).hexdigest(),
        html,
    )


def parse_fed_release(html: str, source_url: str, meeting: date) -> FedDecisionRelease | None:
    """Read the Committee's decision, never a dissent or the effective market rate."""
    expected = _fed_url(meeting)
    text = _Page(html).text
    if source_url != expected or not _contains_day(text, meeting):
        return None
    if re.search(r"\b(corrected|correction|reissued)\b", text, re.I):
        return None
    if not re.search(r"For release at 2:00 p\.m\. E[DS]T", text, re.I):
        return None
    if len(re.findall(r"the Committee decided to", text, re.I)) != 1:
        return None
    decisions = re.findall(
        r"the Committee decided to (maintain|lower|raise) the target range "
        r"for the federal funds rate (at|by)\s+([^<]{1,100})",
        text,
        re.I,
    )
    if len(decisions) != 1:
        return None
    action, preposition, tail = decisions[0]
    if action.lower() == "maintain" and preposition.lower() == "at":
        if re.match(r"\d[\d./\- ]* to \d[\d./\- ]* percent", tail) is None:
            return None
        delta = 0
    elif action.lower() in {"lower", "raise"} and preposition.lower() == "by":
        amount = re.match(r"(1/4|1/2|3/4|1) percentage point\b", tail)
        if amount is None:
            return None
        delta = {"1/4": 25, "1/2": 50, "3/4": 75, "1": 100}[amount[1]]
        if action.lower() == "lower":
            delta = -delta
    else:
        return None
    return FedDecisionRelease(
        meeting,
        delta,
        _publication(meeting, 14),
        source_url,
        hashlib.sha256(html.encode()).hexdigest(),
        html,
    )


class OfficialReleaseProvider:
    """Bounded HTTP reads with immutable successes and a five-minute miss TTL."""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        archive_dir: str | Path | None = None,
    ):
        from sibyl.domains.economics.data.release_archive import ReleaseArchive

        self._client = client
        self._clock = monotonic
        self._now = now
        self._cache: dict[tuple, tuple[float, CPIRelease | FedDecisionRelease | None]] = {}
        self._archive = ReleaseArchive(archive_dir) if archive_dir is not None else None
        self._provenance: dict[tuple, dict] = {}

    def provenance(self, release: CPIRelease | FedDecisionRelease) -> dict:
        """Return only the source snapshot admitted by this archived provider."""
        from sibyl.domains.economics.data.release_archive import identity_for

        identity = identity_for(release)
        cached = self._cache.get(identity)
        if cached is None or cached[1] != release or identity not in self._provenance:
            raise ValueError("Release has no admitted durable source evidence")
        archived = self._archive.read(identity) if self._archive is not None else None
        if (
            archived is None
            or archived.release != release
            or archived.provenance() != self._provenance[identity]
        ):
            raise ValueError("Admitted original-release archive changed or disappeared")
        return dict(self._provenance[identity])

    def _get(self, url: str) -> str:
        if self._client is not None:
            response = self._client.get(url, timeout=15, follow_redirects=False)
        else:
            response = httpx.get(url, timeout=15, follow_redirects=False)
        response.raise_for_status()
        return response.text

    def _read(
        self, key: tuple, load: Callable[[], CPIRelease | FedDecisionRelease | None]
    ) -> CPIRelease | FedDecisionRelease | None:
        cached = self._cache.get(key)
        if cached and (cached[1] is not None or self._clock() - cached[0] < 300):
            return cached[1] if cached[1] is None or cached[1].published_at <= self._now() else None
        try:
            archived = self._archive.read(key) if self._archive is not None else None
            result = archived.release if archived is not None else load()
            if result is not None and result.published_at > self._now():
                result = None
            if result is not None and self._archive is not None:
                archived = archived or self._archive.store(result, captured_at=self._now())
                result = archived.release
                self._provenance[key] = archived.provenance()
        except Exception:
            logger.warning("Official economics release unavailable for %s", key, exc_info=True)
            result = None
        self._cache[key] = (self._clock(), result)
        return result

    def cpi(self, year: int, month: int) -> CPIRelease | None:
        def load() -> CPIRelease | None:
            page = _Page(self._get(_CPI_INDEX))
            next_month = (year + 1, 1) if month == 12 else (year, month + 1)
            candidates = set()
            for link in page.links:
                url = urljoin(_CPI_INDEX, link)
                match = _CPI_URL.fullmatch(url)
                if match and (int(match[3]), int(match[1])) == next_month:
                    candidates.add(url)
            releases = [
                parse_cpi_release(self._get(url), url, year, month) for url in sorted(candidates)
            ]
            valid = [release for release in releases if release is not None]
            return valid[0] if len(valid) == 1 else None

        result = self._read(("CPI", year, month), load)
        return result if isinstance(result, CPIRelease) else None

    def fed(self, meeting: date) -> FedDecisionRelease | None:
        url = _fed_url(meeting)
        result = self._read(
            ("FED", meeting), lambda: parse_fed_release(self._get(url), url, meeting)
        )
        return result if isinstance(result, FedDecisionRelease) else None


def validate_cpi_release(release: CPIRelease) -> CPIRelease:
    """Re-parse stored source evidence before it can become training/evaluation truth."""
    parsed = parse_cpi_release(release.source_html, release.source_url, release.year, release.month)
    if parsed is None or parsed != release:
        raise ValueError("CPI record does not match its original BLS source evidence")
    return parsed


def load_cpi_releases(path: str | Path) -> list[CPIRelease]:
    """Load JSON records with raw archived HTML and verify every declared field.

    A target/provenance label alone is insufficient. Missing evidence, duplicate
    periods, changed values, wrong hashes or corrected source pages fail closed.
    """
    records = json.loads(Path(path).read_text())
    if not isinstance(records, list) or not records:
        raise ValueError("Expected a nonempty list of original CPI release records")
    releases = []
    periods = set()
    for row in records:
        try:
            if row["target_contract"] != CPI_MOM_TARGET:
                raise ValueError("Incompatible CPI target")
            release = CPIRelease(
                year=row["year"],
                month=row["month"],
                value=row["value"],
                published_at=datetime.fromisoformat(row["published_at"]),
                source_url=row["source_url"],
                content_sha256=row["content_sha256"],
                source_html=row["source_html"],
            )
            # Keep source-canonical UTC, not an offset-equivalent caller spelling.
            release = validate_cpi_release(release)
            period = (release.year, release.month)
            if period in periods:
                raise ValueError("Duplicate CPI reference period")
            periods.add(period)
            releases.append(release)
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError("Incomplete original CPI release evidence") from exc
    return sorted(releases, key=lambda release: (release.year, release.month))


def _main() -> None:
    # Data validation only: the R trainer consumes this normalized output before
    # loading/fitting a model. The module never trains, promotes or fetches here.
    import argparse

    parser = argparse.ArgumentParser(description="Validate original CPI release evidence")
    parser.add_argument("--validate", type=Path, required=True)
    args = parser.parse_args()
    rows = []
    for release in load_cpi_releases(args.validate):
        row = asdict(release)
        row.pop("source_html")
        row["published_at"] = release.published_at.isoformat()
        rows.append(row)
    print(json.dumps(rows))


if __name__ == "__main__":
    _main()
