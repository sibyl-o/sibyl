Research digest pipeline — ingest sources, format items, convert to registry entries.

Usage: /research-digest <subcommand> [args]

Subcommands:
  ingest <url> [--domain D]  — Fetch URL, extract actionable ideas, format as digest markdown
  convert <file>             — Parse digest file → registry entries with duplicate checking
  check                      — Cross-reference all digests against registry, report gaps
  add                        — Interactively add a single item to the registry
  scout                      — Run the research source scout
  sweep <domain>             — Domain-focused batch ingestion

---

## Prerequisites

Import the digest helpers:
```python
from sibyl.research.digest import (
    parse_digest_markdown,
    digest_to_registry_entry,
    check_duplicates,
    format_digest_item,
    infer_category,
    _infer_domains,
    slugify,
)
from sibyl.research.registry import ResearchRegistry, ResearchEntry
from sibyl.research.scout import ResearchScout
```

---

## Subcommand: `ingest <url>` [--domain D]

1. Fetch the URL content using the WebFetch tool.
2. Read the fetched content and extract actionable trading/ML ideas relevant to Sibyl's 7 domains (NFL, crypto, economics, MLB, NHL, weather, equities).
3. For each extracted idea, assess:
   - **Novelty**: Is it already in the registry? Check by loading the registry and scanning for similar item_ids/titles.
   - **Actionability**: Is there a specific code change (not vague advice like "use better features")?
   - **Relevance**: Does it apply to prediction markets, binary contracts, or Sibyl's trading pipeline?
4. For each actionable idea, format as digest markdown using `format_digest_item()`:
   - Assign a **tier**: Tier 1 = high impact + low effort, Tier 2 = moderate, Tier 3 = speculative/high effort
   - Identify **target files** in the Sibyl codebase
   - Estimate **effort** in hours
   - Auto-populate `domains` based on target files or the `--domain` flag
5. Show a summary table to the user:
   ```
   | # | Title | Tier | Category | Domains | Files | Effort | Novel? |
   ```
6. Ask the user which digest file to append to (new or existing under `research/`).
7. Write confirmed items to the chosen digest file.

When `--domain` is specified:
- Pre-filter extracted ideas to that domain
- Use domain-weighted quality thresholds (equities items accepted more liberally since coverage is low)
- Pass `domain_filter` to `check_duplicates()` to avoid cross-domain false flagging

---

## Subcommand: `convert <file>`

1. Parse the digest file:
   ```python
   items = parse_digest_markdown(file_path)
   ```
2. For each item, generate a registry entry dict:
   ```python
   entry_dict = digest_to_registry_entry(item)
   ```
3. Run duplicate checking:
   ```python
   flagged = check_duplicates([entry_dict for item in items], registry_dir="research")
   ```
4. Present a preview table to the user:
   ```
   | item_id | title | category | domains | priority | effort | duplicate? |
   ```
5. Ask the user to confirm which items to add (default: all non-duplicates).
6. For each confirmed item, register via:
   ```python
   reg = ResearchRegistry()
   entry = ResearchEntry(**entry_dict)
   reg.register(entry)
   ```
7. Report how many items were added and which categories were updated.

---

## Subcommand: `check`

1. Find all digest files:
   ```python
   from pathlib import Path
   digests = list(Path("research").glob("*-digest.md"))
   unified = Path("research/unified-research-digest.md")
   if unified.exists():
       digests.append(unified)
   ```
2. Parse all items from all digests.
3. Load the registry: `reg = ResearchRegistry()`
4. Cross-reference using `check_duplicates()` and title/id matching.
5. Report three categories:
   - **In digest but not registry** (gaps — candidates for `convert`)
   - **In registry but not any digest** (registry-only — added directly)
   - **Duplicates across digest files** (items appearing in multiple digests)
6. Show a summary table with counts per category.

---

## Subcommand: `add`

Interactive single-item addition:

1. Prompt the user for: title, sources, finding, action, files, effort, tier, domains.
2. Generate the item_id via `slugify(title)`.
3. Infer category or ask the user.
4. Run `check_duplicates()` on the single item.
5. If no duplicates (or user confirms), register via `ResearchRegistry.register()`.
6. Optionally append the formatted item to a digest file.

---

## Subcommand: `scout`

Run the research source scout to discover new research URLs.

```
/research-digest scout              — Run scout sweep of due sources
/research-digest scout --status     — Show last sweep timestamps
/research-digest scout --sources    — List configured sources
```

The scout subcommand:
1. Load `configs/research_sources.toml` via `ResearchScout()`
2. Check which sources are due for scanning (`scout.sources_due()`)
3. For ArXiv: construct API query URL, return for fetching
4. For Reddit: use Reddit MCP tools to get top posts from configured subreddits
5. For Web: fetch page using access_method (webfetch → tavily → firecrawl fallback)
6. Write discovered URLs to `research/scout-pending.md`
7. Report summary table: source | items found | domain focus

Or run via CLI: `sibyl research scout --run`

---

## Subcommand: `sweep <domain>`

Domain-focused batch ingestion:
1. Filter scout results (or all sources) by domain
2. For each promising URL, run the `ingest` workflow
3. Batch all items into a domain-specific digest file
4. Run `convert` with `domain_filter` to avoid cross-domain false dedup

Example:
```
/research-digest sweep equities    — Ingest all equities-focused scout results
/research-digest sweep nfl         — Ingest NFL-focused results
```

---

## Key Functions Reference

| Function | Purpose |
|----------|---------|
| `parse_digest_markdown(path)` | Parse `### N.N Title [Tier N]` format → `DigestItem` list |
| `digest_to_registry_entry(item)` | Convert DigestItem → ResearchEntry-compatible dict |
| `check_duplicates(items, registry_dir, domain_filter)` | 3-layer dedup (id, code targets, title Jaccard) |
| `format_digest_item(..., domains)` | Format back to digest markdown with optional domains |
| `_infer_domains(item)` | Infer domains from file paths (`domains/{name}/` patterns) |
| `slugify(title)` | Generate kebab-case item_id from title |
| `infer_category(item)` | Map section heading → registry category |
| `effort_to_enum(str)` | "~2 hrs" → "medium" |
| `tier_to_priority(int)` | Tier 1→P2, Tier 2→P3, Tier 3→P4 |

---

## Digest File Format

Each digest file uses this structure:

```markdown
## Category N: Section Name

### N.N Item Title [Tier N]
**Sources**: Source #1, Source #2
**Finding**: What was discovered or validated.
**Action**: Specific code changes to make.
**Files**: `src/sibyl/path/file.py`, `src/sibyl/other/file.py`
**Effort**: ~N hrs
**Domains**: equities, nfl
```

Valid categories for the registry: backtesting, calibration, deep_learning, drift, ensemble,
equities, execution, feature_engineering, feature_selection, llm_signals, microstructure,
monitoring, portfolio, regime, risk, sizing, sports, strategy, weather.
