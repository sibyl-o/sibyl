"""Research digest parsing, conversion, and deduplication utilities.

Converts structured markdown digest files into ResearchEntry-compatible dicts,
checks for duplicates against the existing registry, and formats items back
to markdown for the ingest workflow.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class DigestItem:
    """Parsed item from a digest markdown file."""

    number: str  # e.g. "1.1", "9.3"
    title: str
    tier: int  # 1-3
    sources: str
    finding: str
    action: str
    files: list[str]  # target file paths
    effort: str  # e.g. "~2 hrs"
    section: str  # parent category heading (e.g. "Volatility Risk Premium")
    domains: list[str] = field(default_factory=list)  # e.g. ["equities", "nfl"]


# ---------------------------------------------------------------------------
# Section → registry category mapping
# ---------------------------------------------------------------------------

SECTION_TO_CATEGORY: dict[str, str] = {
    "Volatility Risk Premium": "strategy",
    "VRP": "strategy",
    "Regime Detection": "regime",
    "Options & Volatility Surface": "feature_engineering",
    "Options": "feature_engineering",
    "Position Sizing & Kelly": "sizing",
    "Position Sizing": "sizing",
    "Kelly": "sizing",
    "Execution & Microstructure": "execution",
    "Execution": "execution",
    "Features & Calendar Signals": "feature_engineering",
    "Features": "feature_engineering",
    "Portfolio & Allocation": "portfolio",
    "Portfolio": "portfolio",
    "Calibration, Validation": "calibration",
    "Calibration": "calibration",
    "Validation": "calibration",
    "LLM & Sentiment": "llm_signals",
    "LLM": "llm_signals",
    "Prediction Market": "strategy",
    "Signal Combination": "ensemble",
    "Deep Learning": "deep_learning",
    "Mean Reversion": "strategy",
    "Equities-Specific": "equities",
    "Equities": "equities",
    "Sports Analytics": "sports",
    "Sports Betting": "sports",
    "NFL Analytics": "sports",
    "MLB Analytics": "sports",
    "NHL Analytics": "sports",
    "Infrastructure": "infrastructure",
    "Tooling": "infrastructure",
    "Language": "infrastructure",
    "Languages": "infrastructure",
    "Architecture": "infrastructure",
    "MCP Servers": "infrastructure",
    "OCaml": "infrastructure",
    "Data Engineering": "infrastructure",
    "Miscellaneous": "monitoring",
    "Microstructure": "microstructure",
    "Risk": "risk",
    "Drift": "drift",
    "Weather": "weather",
}

# Fallback: file path prefix → category
_FILE_PREFIX_TO_CATEGORY: dict[str, str] = {
    "trading/": "strategy",
    "execution/": "execution",
    "risk/": "risk",
    "learning/": "ensemble",
    "monitoring/": "monitoring",
    "domains/crypto/feature": "feature_engineering",
    "domains/weather/": "weather",
    "domains/equities/": "equities",
    "domains/economics/": "strategy",
    "domains/shared/": "feature_engineering",
    "domains/nfl/": "sports",
    "domains/mlb/": "sports",
    "domains/nhl/": "sports",
    "backtesting/": "backtesting",
}


# ---------------------------------------------------------------------------
# Slugify
# ---------------------------------------------------------------------------

def slugify(title: str) -> str:
    """Generate kebab-case item_id from title.

    >>> slugify("VRP Regime Conditioning by VIX Level")
    'vrp-regime-conditioning-by-vix-level'
    >>> slugify("Delta-Hedging P&L Decomposition (Ahmad-Wilmott)")
    'delta-hedging-pl-decomposition'
    """
    # Strip parenthetical suffixes
    s = re.sub(r"\s*\([^)]*\)\s*$", "", title)
    # Remove special chars except hyphens and spaces
    s = re.sub(r"[^a-zA-Z0-9\s-]", "", s)
    # Lowercase, replace spaces with hyphens
    s = s.strip().lower()
    s = re.sub(r"\s+", "-", s)
    # Collapse multiple hyphens
    s = re.sub(r"-{2,}", "-", s)
    # Strip leading/trailing hyphens
    return s.strip("-")


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

# Match: ### 1.1 Title Here [Tier 1]
_HEADER_RE = re.compile(
    r"^###\s+"
    r"(?P<number>\d+\.\d+)\s+"
    r"(?P<title>.+?)\s+"
    r"\[Tier\s+(?P<tier>\d+)\]"
    r"\s*$",
)

# Match: ## Category N: Section Title
_SECTION_RE = re.compile(r"^##\s+(?:Category\s+\d+:\s*)?(.+)$")


def parse_digest_markdown(path: str | Path) -> list[DigestItem]:
    """Parse structured digest markdown into DigestItem objects.

    Handles the format used in unified-research-digest.md::

        ## Category 1: Volatility Risk Premium (VRP)

        ### 1.1 VRP Regime Conditioning by VIX Level [Tier 1]
        **Sources**: Elite Trader #1, ...
        **Finding**: ...
        **Action**: ...
        **Files**: `file1`, `file2`
        **Effort**: ~2 hrs
    """
    text = Path(path).read_text()
    lines = text.splitlines()

    items: list[DigestItem] = []
    current_section = ""
    i = 0

    while i < len(lines):
        line = lines[i]

        # Track section headings
        sec_m = _SECTION_RE.match(line)
        if sec_m and not _HEADER_RE.match(line):
            # Clean section: strip trailing parentheticals like "(VRP)"
            raw = sec_m.group(1).strip()
            raw = re.sub(r"\s*\([^)]*\)\s*$", "", raw)
            current_section = raw
            i += 1
            continue

        # Match item header
        hdr_m = _HEADER_RE.match(line)
        if hdr_m:
            number = hdr_m.group("number")
            title = hdr_m.group("title").strip()
            tier = int(hdr_m.group("tier"))

            # Parse body fields
            sources = ""
            finding = ""
            action = ""
            files: list[str] = []
            effort = ""
            domains: list[str] = []

            i += 1
            while i < len(lines):
                bline = lines[i].strip()
                if (
                    not bline
                    or bline.startswith("###")
                    or bline.startswith("## ")
                    or bline.startswith("---")
                ):
                    break

                if bline.startswith("**Sources**:"):
                    sources = bline.split(":", 1)[1].strip()
                elif bline.startswith("**Finding**:"):
                    finding = bline.split(":", 1)[1].strip()
                elif bline.startswith("**Action**:"):
                    action = bline.split(":", 1)[1].strip()
                elif bline.startswith("**Files**:"):
                    raw_files = bline.split(":", 1)[1].strip()
                    files = [
                        f.strip().strip("`")
                        for f in raw_files.split(",")
                        if f.strip()
                    ]
                elif bline.startswith("**Effort**:"):
                    effort = bline.split(":", 1)[1].strip()
                elif bline.startswith("**Domains**:"):
                    raw_domains = bline.split(":", 1)[1].strip()
                    domains = [d.strip() for d in raw_domains.split(",") if d.strip()]
                i += 1

            items.append(DigestItem(
                number=number,
                title=title,
                tier=tier,
                sources=sources,
                finding=finding,
                action=action,
                files=files,
                effort=effort,
                section=current_section,
                domains=domains,
            ))
            continue

        i += 1

    return items


# ---------------------------------------------------------------------------
# Category inference
# ---------------------------------------------------------------------------

def infer_category(item: DigestItem) -> str:
    """Map digest section heading + code targets → registry category.

    Uses SECTION_TO_CATEGORY dict first, then file-path heuristics as fallback.
    """
    # Try section heading (exact and substring match)
    section = item.section.strip()
    if section in SECTION_TO_CATEGORY:
        return SECTION_TO_CATEGORY[section]
    # Substring match on section
    for key, cat in SECTION_TO_CATEGORY.items():
        if key.lower() in section.lower():
            return cat

    # File-path heuristic fallback
    for fpath in item.files:
        for prefix, cat in _FILE_PREFIX_TO_CATEGORY.items():
            if prefix in fpath:
                return cat

    return "monitoring"  # last-resort fallback


# ---------------------------------------------------------------------------
# Domain inference from file paths
# ---------------------------------------------------------------------------

_ALL_DOMAINS = ("nfl", "crypto", "mlb", "nhl", "weather", "economics", "equities")


def _infer_domains(item: DigestItem) -> list[str]:
    """Infer target domains from file paths in a digest item.

    Scans code_target file paths for ``domains/{name}/`` patterns.
    Returns sorted list of matched domain names, empty if none match.
    """
    domains: set[str] = set()
    for fpath in item.files:
        for d in _ALL_DOMAINS:
            if f"domains/{d}/" in fpath:
                domains.add(d)
    return sorted(domains)


# ---------------------------------------------------------------------------
# Effort / tier conversions
# ---------------------------------------------------------------------------

def effort_to_enum(effort_str: str) -> str:
    """Convert human effort string to registry enum.

    >>> effort_to_enum("~1 hr")
    'low'
    >>> effort_to_enum("~4 hrs")
    'medium-high'
    """
    # Extract numeric hours
    m = re.search(r"(\d+(?:\.\d+)?)", effort_str)
    if not m:
        return "medium"
    hours = float(m.group(1))
    if hours < 2:
        return "low"
    if hours < 4:
        return "medium"
    if hours < 6:
        return "medium-high"
    return "high"


def tier_to_priority(tier: int) -> int:
    """Map digest tier to registry priority.

    Tier 1 → priority 2, Tier 2 → priority 3, Tier 3 → priority 4.
    Priority 1 is reserved for foundational items.
    """
    return min(tier + 1, 4)


def tier_to_ev_impact(tier: int) -> str:
    """Map digest tier to expected value impact.

    Tier 1 → 'significant', Tier 2 → 'moderate', Tier 3 → 'marginal'.
    """
    return {1: "significant", 2: "moderate"}.get(tier, "marginal")


# ---------------------------------------------------------------------------
# Conversion to registry entry
# ---------------------------------------------------------------------------

def digest_to_registry_entry(
    item: DigestItem,
    category: str | None = None,
) -> dict[str, Any]:
    """Convert a DigestItem to a ResearchEntry-compatible dict.

    Auto-infers category from section heading if not provided.
    """
    cat = category or infer_category(item)
    item_id = slugify(item.title)

    code_targets = [
        {"file": f, "symbol": "", "action": "modify", "notes": ""}
        for f in item.files
    ]

    return {
        "item_id": item_id,
        "title": item.title,
        "category": cat,
        "status": "proposed",
        "priority": tier_to_priority(item.tier),
        "effort": effort_to_enum(item.effort),
        "ev_impact": tier_to_ev_impact(item.tier),
        "papers": [],
        "code_targets": code_targets,
        "depends_on": [],
        "blocks": [],
        "new_deps": [],
        "domains": item.domains if item.domains else _infer_domains(item),
        "notes_file": "",
        "proposed_at": datetime.now(UTC).isoformat(),
        "evaluated_at": None,
        "implemented_at": None,
        "implemented_in_session": None,
        "benchmark": None,
    }


# ---------------------------------------------------------------------------
# Duplicate checking
# ---------------------------------------------------------------------------

def _jaccard(a: set[str], b: set[str]) -> float:
    """Jaccard similarity between two sets."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _title_words(title: str) -> set[str]:
    """Extract meaningful words from a title (lowercase, skip short words)."""
    stop = {"a", "an", "the", "by", "for", "in", "of", "on", "to", "and", "or", "vs", "with"}
    words = re.findall(r"[a-zA-Z]{2,}", title.lower())
    return {w for w in words if w not in stop}


def _file_specificity_score(
    overlap: set[str],
    file_freq: dict[str, int],
) -> float:
    """Score file overlap weighted by inverse frequency (specificity).

    Files targeted by many registry items are "hub files" (e.g.
    ``feature_extractor.py``) and contribute less to the overlap signal.
    Files targeted by few items indicate genuinely related work.

    Score = sum(1 / freq(file)) for each overlapping file.

    Examples:
        Two files each appearing in 1 item  → score = 2.0  (strong overlap)
        Two files each appearing in 10 items → score = 0.2  (hub overlap)
    """
    if not overlap:
        return 0.0
    return sum(1.0 / max(file_freq.get(f, 1), 1) for f in overlap)


def check_duplicates(
    new_items: list[dict[str, Any]],
    registry_dir: str | Path = "research",
    domain_filter: str | None = None,
) -> list[tuple[dict[str, Any], list[str]]]:
    """Check new items against existing registry for duplicates.

    Returns list of (item, [reasons]) for flagged items.
    Three detection layers:
    1. item_id exact match
    2. code_target file overlap weighted by specificity — hub files like
       ``feature_extractor.py`` (targeted by many items) contribute less
       than specific files.  Threshold = 1.0 (one "unique file" equivalent).
    3. Title word Jaccard similarity > 0.4

    When *domain_filter* is set, only compare against existing items that
    include that domain.  This prevents equities items from being
    false-flagged by crypto items sharing similar file patterns.
    """
    from sibyl.research.registry import ResearchRegistry

    reg = ResearchRegistry(registry_dir=registry_dir)
    existing = reg.list_items()

    if domain_filter:
        existing = [e for e in existing if domain_filter in e.domains]

    existing_ids = {e.item_id for e in existing}
    existing_files: dict[str, set[str]] = {}
    existing_titles: dict[str, set[str]] = {}
    existing_raw_titles: dict[str, str] = {}

    # Build file frequency map — how many items target each file
    file_freq: dict[str, int] = {}
    for e in existing:
        files = {t.get("file", "") for t in e.code_targets if t.get("file")}
        existing_files[e.item_id] = files
        existing_titles[e.item_id] = _title_words(e.title)
        existing_raw_titles[e.item_id] = e.title
        for f in files:
            file_freq[f] = file_freq.get(f, 0) + 1

    flagged: list[tuple[dict[str, Any], list[str]]] = []
    for item in new_items:
        reasons: list[str] = []
        item_id = item.get("item_id", "")
        title = item.get("title", "")
        code_targets = item.get("code_targets", [])
        new_files = {t.get("file", "") for t in code_targets if t.get("file")}
        new_title_words = _title_words(title)

        # Layer 1: exact item_id match
        if item_id in existing_ids:
            reasons.append(f"item_id '{item_id}' already exists")

        # Layer 2: specificity-weighted code_target overlap
        for eid, efiles in existing_files.items():
            overlap = new_files & efiles
            if len(overlap) >= 2:
                score = _file_specificity_score(overlap, file_freq)
                if score >= 1.0:
                    file_details = ", ".join(
                        f"{f} (freq={file_freq.get(f, 1)})"
                        for f in sorted(overlap)
                    )
                    reasons.append(
                        f"code_target overlap with '{eid}' — "
                        f"specificity={score:.2f} (threshold=1.0), "
                        f"{len(overlap)} files: {file_details}"
                    )
                    break

        # Layer 3: title Jaccard similarity
        for eid, ewords in existing_titles.items():
            sim = _jaccard(new_title_words, ewords)
            if sim > 0.4:
                existing_title = existing_raw_titles.get(eid, eid)
                reasons.append(
                    f"title similar to '{eid}' (Jaccard={sim:.2f}) "
                    f"— existing: \"{existing_title}\""
                )
                break

        if reasons:
            flagged.append((item, reasons))

    return flagged


# ---------------------------------------------------------------------------
# Formatting (for ingest output)
# ---------------------------------------------------------------------------

def format_digest_item(
    title: str,
    sources: str,
    finding: str,
    action: str,
    files: list[str],
    effort: str,
    tier: int,
    number: str,
    domains: list[str] | None = None,
) -> str:
    """Format a single item as digest markdown.

    >>> s = format_digest_item("Test", "Source #1", "Found X", "Do Y",
    ...     ["a.py", "b.py"], "~2 hrs", 1, "1.1")
    >>> "### 1.1 Test [Tier 1]" in s
    True
    """
    files_str = ", ".join(f"`{f}`" for f in files)
    lines = [
        f"### {number} {title} [Tier {tier}]",
        f"**Sources**: {sources}",
        f"**Finding**: {finding}",
        f"**Action**: {action}",
        f"**Files**: {files_str}",
        f"**Effort**: {effort}",
    ]
    if domains:
        lines.append(f"**Domains**: {', '.join(domains)}")
    return "\n".join(lines) + "\n"
