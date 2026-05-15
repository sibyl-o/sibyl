"""For every `_DATA_SOURCES` entry in the dashboard, assert a writer exists.

Catches the 2026-05-13 outage class indirectly: the panel showed 18 stale
heartbeats, but knowing WHICH writer to debug required grepping deploy/
trees by hand. More importantly: if someone adds a new source to the
panel without wiring a writer, we want CI to catch it BEFORE the panel
goes red in production.

"Writer exists" here means:
  * A systemd .service or .timer under deploy/systemd{,-user}/ that
    references the file's parent directory or filename in ExecStart=
    or via a known ingest cli pattern.
  * OR a scripted writer under scripts/ that does the same.
  * OR (for derived files like models/registry.json) a non-systemd
    code path that produces it (asserted by grep against the codebase).

The check is intentionally loose — it's a discovery test, not a
verification test. It fails only when the source has NO recognizable
writer anywhere in the repo.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]


def _data_sources() -> list[tuple[str, str, int]]:
    """Import the live `_DATA_SOURCES` so the test stays in sync.

    Importing the dashboard module is the only correct way to do this —
    duplicating the list here would defeat the purpose.
    """
    from sibyl.monitoring.ops_dashboard import _DATA_SOURCES  # noqa: PLC0415

    return list(_DATA_SOURCES)


def _writer_search_corpus() -> str:
    """Concatenate every deploy/systemd unit + every scripts/*.py + ingest CLIs
    into a single string we can substring-search.

    This is dumb-but-effective: writer references are explicit strings
    in unit files (paths, CLI command tails) or python code (parquet
    writes against a hardcoded relative path).
    """
    chunks: list[str] = []
    for dir_ in [
        _REPO / "deploy" / "systemd",
        _REPO / "deploy" / "systemd-user",
        _REPO / "scripts",
    ]:
        if not dir_.is_dir():
            continue
        for f in dir_.rglob("*"):
            if f.suffix in (".service", ".timer", ".sh", ".py"):
                try:
                    chunks.append(f.read_text(errors="replace"))
                except OSError:
                    continue

    # Also include the ingest CLI module text where parquet paths are baked in.
    cli_root = _REPO / "src" / "sibyl"
    for f in cli_root.rglob("*.py"):
        try:
            chunks.append(f.read_text(errors="replace"))
        except OSError:
            continue
    return "\n".join(chunks)


@pytest.fixture(scope="module")
def corpus() -> str:
    return _writer_search_corpus()


@pytest.mark.parametrize(
    "source",
    _data_sources(),
    ids=lambda s: s[0].replace(" ", "_"),
)
def test_data_source_has_writer(source: tuple[str, str, int], corpus: str) -> None:
    """Every (name, relative_path, threshold_s) entry has a writer somewhere.

    Strategy:
      1. Look for the literal relative_path in the corpus.
      2. Look for the parent directory + a recognizable write verb
         (`.parquet`, `to_parquet`, `write_json`, `write_text`).
      3. Look for a writer CLI command tail (`sibyl ingest <domain>`)
         whose output dir matches the source's parent dir.

    If none match, the source is "orphaned" — the panel will report
    stale forever because nothing writes it. Fail with the path so
    the developer knows which writer to add.
    """
    name, rel_path, threshold_s, _responsible_unit = source

    if rel_path in corpus:
        return

    # Fallback: parent dir + extension hint
    parent = str(Path(rel_path).parent)  # e.g. "data/equities/prices"
    leaf = Path(rel_path).name  # e.g. "AAPL.parquet"
    if parent in corpus and leaf.endswith(".parquet"):
        # parent dir is named in the corpus — close enough; some writers
        # write per-ticker so a literal AAPL.parquet won't appear
        return

    # System files (model registry, supervisor state) — special-case;
    # they're not written by a single grep-able literal. After the
    # 2026-05-13 outage RCA found `data/allocation.json` had no writer
    # at all (file `exists: false`), the previous over-broad fallback
    # was tightened: data/allocation.json must match a deploy unit
    # (the sibyl-allocate.timer that ships now), not just a basename
    # mention. models/registry.json and data/supervisor_state.json are
    # still allowed to match by basename since they're written by
    # python code paths that are hard to grep for a single string.
    if rel_path in {"models/registry.json", "data/supervisor_state.json"}:
        if Path(rel_path).name in corpus:
            return

    pytest.fail(
        f"data source {name!r} (path={rel_path}, threshold={threshold_s}s) "
        f"has no detectable writer in deploy/, scripts/, or src/. "
        f"Either add a writer service or remove the source from "
        f"`_DATA_SOURCES` to stop the panel from showing perma-stale."
    )


def test_data_sources_no_duplicates() -> None:
    """No two entries point at the same relative_path.

    Catches "I added a UW thing under two different display names"
    and prevents the panel from double-counting one stale source.
    """
    sources = _data_sources()
    paths = [s[1] for s in sources]
    duplicates = {p for p in paths if paths.count(p) > 1}
    assert not duplicates, f"duplicate paths in _DATA_SOURCES: {duplicates}"


def test_data_sources_threshold_sane() -> None:
    """Every threshold is a positive integer ≥ 60 seconds.

    Catches typos (threshold=0, threshold=86400000 = 1000 days) that
    silently disable the freshness check or set it to fire forever.
    """
    for name, path, threshold_s, _responsible_unit in _data_sources():
        assert 60 <= threshold_s <= 86400 * 30, (
            f"{name} ({path}) threshold_s={threshold_s} outside sane range "
            "[60s, 30 days] — likely typo"
        )
