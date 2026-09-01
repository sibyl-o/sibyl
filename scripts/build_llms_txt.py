#!/usr/bin/env python3
"""Generate ``docs/llms.txt`` (curated index) and ``docs/llms-full.txt`` (full bundle).

This is the local, private equivalent of submitting the repo to context7.com — it
produces the two files of the `llms.txt` convention (https://llmstxt.org) so any
LLM or RAG tool can consume Sibyl's documentation **without anything leaving the
machine**. Nothing here calls a network service.

Scope is curated on purpose: a 1000-file trading repo has 700+ incidental
README.md files (ephemeral session worktrees, generated reports, caches). Those
are noise for a docs map. We include the hand-authored documentation: the root
CLAUDE.md/README.md, the top-level ``docs/*.md``, ADRs, runbooks, postmortems,
the curated ``docs/`` topic subdirs, and the maintained component READMEs.

Descriptions: each entry's one-liner comes from ``docs/llms_index.json`` when
present (authored/curated summaries), otherwise it is auto-extracted from the
file's H1 + first paragraph/blockquote. So the bundle always regenerates from
current file contents; only the *descriptions* are optionally enriched.

Usage::

    python scripts/build_llms_txt.py              # build both files
    python scripts/build_llms_txt.py --list       # print curated paths, one per line
    python scripts/build_llms_txt.py --list-json   # print curated paths as a JSON array
    python scripts/build_llms_txt.py --exclude-sensitive   # drop files flagged sensitive
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# --- curated scope --------------------------------------------------------- #
# Top-level hand-authored docs (repo root).
ROOT_DOCS = ["CLAUDE.md", "README.md"]

# ``docs/`` topic subdirs to include in full (every *.md inside).
DOCS_SUBDIRS = [
    "adr",
    "decisions",
    "runbooks",
    "postmortems",
    "festina",
    "openclaw",
    "research",
    "scoping",
]

# Path substrings that disqualify any candidate file. Keeps the ephemeral and
# generated noise out: session worktrees, build output, caches, vendored deps,
# and the high-volume historical ``docs/audits`` + ``docs/plans`` archives.
EXCLUDE_SUBSTRINGS = [
    "/.git/",
    "/.venv/",
    "/node_modules/",
    "/data/",
    "/htmlcov/",
    "/_build/",
    "/.claude/worktrees/",
    "/reports/",
    "/.pytest_cache/",
    "/_archive/",
    "/docs/audits/",
    "/docs/plans/",
    "/docs/patches/",
]

INDEX_JSON = REPO_ROOT / "docs" / "llms_index.json"
OUT_INDEX = REPO_ROOT / "docs" / "llms.txt"
OUT_FULL = REPO_ROOT / "docs" / "llms-full.txt"

PROJECT_BLURB = (
    "Sibyl is a domain-agnostic prediction-market and cross-sectional equities "
    "trading system. Equities v7 (LightGBM LambdaRank, Rank IC 0.0474 / IR 1.331 on "
    "the ADR-028 shared-calendar basis; gate bar 0.0563) is the "
    "canonical production strategy under the Festina weekly operating mode; seven "
    "domains (NFL, MLB, NHL, Weather, Economics, Crypto, Equities) run autonomous "
    "paper-trading flywheels, with a parallel CME futures overlay and an OCaml "
    "derivatives kernel. This bundle is the curated, hand-authored documentation: "
    "architecture decisions (ADRs), operational runbooks, component READMEs, and "
    "the top-level reference docs."
)


def _excluded(path: Path) -> bool:
    # Compare with surrounding slashes so substrings match path *segments*.
    s = "/" + str(path.relative_to(REPO_ROOT)).replace("\\", "/") + "/"
    return any(sub in s for sub in EXCLUDE_SUBSTRINGS)


def curated_files() -> list[Path]:
    """Return the curated doc set, de-duplicated and stably ordered."""
    found: set[Path] = set()

    for rel in ROOT_DOCS:
        p = REPO_ROOT / rel
        if p.is_file():
            found.add(p)

    # Top-level docs/*.md (non-recursive).
    for p in (REPO_ROOT / "docs").glob("*.md"):
        if p.is_file() and not _excluded(p):
            found.add(p)

    # Curated docs/ topic subdirs (recursive).
    for sub in DOCS_SUBDIRS:
        for p in (REPO_ROOT / "docs" / sub).rglob("*.md"):
            if p.is_file() and not _excluded(p):
                found.add(p)

    # Maintained component READMEs anywhere in the tree (minus the noise).
    for p in REPO_ROOT.rglob("README.md"):
        if p.is_file() and not _excluded(p):
            found.add(p)

    return sorted(found, key=lambda p: _section_rank(p) + (str(p.relative_to(REPO_ROOT)).lower(),))


def rel(path: Path) -> str:
    return str(path.relative_to(REPO_ROOT)).replace("\\", "/")


# --- section assignment (auto fallback) ------------------------------------ #
def auto_section(path: Path) -> str:
    r = rel(path)
    if r in ("CLAUDE.md", "README.md"):
        return "Overview"
    if r.startswith("docs/adr/") or r.startswith("docs/decisions/"):
        return "Architecture & Decisions"
    if r.startswith("docs/runbooks/") or r.startswith("docs/postmortems/"):
        return "Operations & Runbooks"
    if r.startswith("docs/") and r.count("/") == 1:
        return "Top-level Reference"
    if r.startswith("docs/"):
        return "Reference Topics"
    if r.startswith("src/sibyl/domains/"):
        return "Domain Components"
    if r.startswith("src/sibyl/"):
        return "Code Components"
    return "Development & Infra"


# Stable ordering of sections in the index / bundle.
_SECTION_ORDER = [
    "Overview",
    "Top-level Reference",
    "Architecture & Decisions",
    "Operations & Runbooks",
    "Code Components",
    "Domain Components",
    "Development & Infra",
    "Reference Topics",
]


def _section_rank(path: Path) -> tuple:
    sec = auto_section(path)
    try:
        return (_SECTION_ORDER.index(sec),)
    except ValueError:
        return (len(_SECTION_ORDER),)


# --- description auto-extraction -------------------------------------------- #
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")  # [text](url) -> text
_HTML_RE = re.compile(r"<[^>]+>")


def _humanize(path: Path) -> str:
    stem = path.stem
    if stem.upper() == "README":
        return rel(path.parent) + "/" if path.parent != REPO_ROOT else "README"
    return stem.replace("-", " ").replace("_", " ").strip().title()


def extract_title_and_summary(path: Path) -> tuple[str, str]:
    """Best-effort (title, one-line summary) from a markdown file."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _humanize(path), ""

    title = ""
    summary = ""
    lines = text.splitlines()

    for line in lines:
        if line.startswith("# "):
            title = line[2:].strip()
            break
    if not title:
        title = _humanize(path)

    # Prefer a leading blockquote summary, else first real paragraph.
    in_code = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        if stripped.startswith(">"):
            summary = stripped.lstrip("> ").strip()
            break
        if stripped.startswith(("- ", "* ", "|", "!", "<", "[![")):
            continue
        summary = stripped
        break

    summary = _LINK_RE.sub(r"\1", summary)
    summary = _HTML_RE.sub("", summary)
    summary = re.sub(r"\s+", " ", summary).strip(" *_`")
    if len(summary) > 200:
        summary = summary[:197].rstrip() + "..."
    return title, summary


def load_index_overrides() -> dict[str, dict]:
    if not INDEX_JSON.is_file():
        return {}
    try:
        raw = json.loads(INDEX_JSON.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:  # pragma: no cover - defensive
        print(f"warning: could not read {INDEX_JSON}: {exc}", file=sys.stderr)
        return {}
    out: dict[str, dict] = {}
    for entry in raw if isinstance(raw, list) else raw.get("docs", []):
        path = entry.get("path")
        if path:
            out[path.replace("\\", "/")] = entry
    return out


def build_entry(path: Path, overrides: dict[str, dict]) -> dict:
    r = rel(path)
    ov = overrides.get(r, {})
    title, summary = extract_title_and_summary(path)
    return {
        "path": r,
        "title": ov.get("title") or title,
        "summary": ov.get("summary") or summary,
        "section": ov.get("section") or auto_section(path),
        "sensitive": bool(ov.get("sensitive", False)),
        "sensitive_reason": ov.get("sensitive_reason", ""),
    }


# --- output builders -------------------------------------------------------- #
def write_index(entries: list[dict]) -> None:
    lines = ["# Sibyl", "", f"> {PROJECT_BLURB}", ""]
    lines += [
        "This is a curated index of Sibyl's documentation (the `llms.txt` "
        "convention). Paths are relative to the repository root. The companion "
        "`docs/llms-full.txt` inlines the full text of every entry below.",
        "",
        "Regenerate with `python scripts/build_llms_txt.py`. ⚠ marks files that "
        "describe internal infrastructure/secret-management — fine locally, but "
        "do not paste this bundle into external/public tools.",
        "",
    ]

    by_section: dict[str, list[dict]] = {}
    for e in entries:
        by_section.setdefault(e["section"], []).append(e)

    ordered = [s for s in _SECTION_ORDER if s in by_section]
    ordered += sorted(s for s in by_section if s not in _SECTION_ORDER)

    for sec in ordered:
        lines.append(f"## {sec}")
        lines.append("")
        for e in sorted(by_section[sec], key=lambda x: x["path"].lower()):
            mark = "⚠ " if e["sensitive"] else ""
            desc = f": {e['summary']}" if e["summary"] else ""
            lines.append(f"- {mark}[{e['title']}]({e['path']}){desc}")
        lines.append("")

    OUT_INDEX.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def write_full(entries: list[dict], exclude_sensitive: bool) -> int:
    sep = "=" * 79
    header = [
        "# Sibyl — Full Documentation Bundle",
        "",
        "Generated by scripts/build_llms_txt.py — do not edit by hand.",
        "Local artifact: nothing here was sent to any external service.",
        "",
        "⚠ Contains internal infrastructure and secret-management documentation "
        "(key names, host layout, deploy topology). Safe for local LLM/RAG use; "
        "do NOT paste into public chatbots or third-party doc indexes.",
        "",
    ]

    included = [e for e in entries if not (exclude_sensitive and e["sensitive"])]

    header.append(f"{len(included)} documents. Table of contents:")
    header.append("")
    for e in included:
        header.append(f"  - {e['path']}")
    header.append("")

    body: list[str] = []
    for e in included:
        path = REPO_ROOT / e["path"]
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:  # pragma: no cover - defensive
            content = f"(could not read: {exc})"
        body.append(sep)
        body.append(f"FILE: {e['path']}")
        if e["sensitive"]:
            body.append(f"SENSITIVE: {e['sensitive_reason'] or 'internal infra/secret-management'}")
        body.append(sep)
        body.append("")
        body.append(content.rstrip())
        body.append("")
        body.append("")

    OUT_FULL.write_text("\n".join(header) + "\n".join(body).rstrip() + "\n", encoding="utf-8")
    return len(included)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true", help="print curated paths, one per line")
    ap.add_argument("--list-json", action="store_true", help="print curated paths as JSON array")
    ap.add_argument(
        "--exclude-sensitive",
        action="store_true",
        help="omit files flagged sensitive from llms-full.txt",
    )
    args = ap.parse_args()

    files = curated_files()

    if args.list:
        for p in files:
            print(rel(p))
        return 0
    if args.list_json:
        print(json.dumps([rel(p) for p in files]))
        return 0

    overrides = load_index_overrides()
    entries = [build_entry(p, overrides) for p in files]

    write_index(entries)
    n_full = write_full(entries, args.exclude_sensitive)

    full_kb = OUT_FULL.stat().st_size / 1024
    idx_kb = OUT_INDEX.stat().st_size / 1024
    n_sensitive = sum(1 for e in entries if e["sensitive"])
    print(f"wrote {rel(OUT_INDEX)}  ({len(entries)} entries, {idx_kb:.1f} KB)")
    print(f"wrote {rel(OUT_FULL)}  ({n_full} files inlined, {full_kb:.1f} KB)")
    if overrides:
        print(
            f"  descriptions: {len(overrides)} curated from {rel(INDEX_JSON)}, rest auto-extracted"
        )
    else:
        print(f"  descriptions: all auto-extracted ({rel(INDEX_JSON)} not present)")
    if n_sensitive:
        kept = "excluded from bundle" if args.exclude_sensitive else "kept (local use)"
        print(f"  sensitive files: {n_sensitive} flagged, {kept}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
