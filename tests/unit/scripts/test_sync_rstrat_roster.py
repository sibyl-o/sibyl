import importlib.util
import re
import sys
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "sync_rstrat_roster",
    Path(__file__).resolve().parents[3] / "scripts" / "sync_rstrat_roster.py",
)
sync_rstrat_roster = importlib.util.module_from_spec(_SPEC)
sys.modules["sync_rstrat_roster"] = sync_rstrat_roster
_SPEC.loader.exec_module(sync_rstrat_roster)


class _Row:
    def __init__(self, theme, kind="strategy", edge="", pkg=""):
        self.theme = theme
        self.kind = kind
        self.edge = edge
        self.pkg = pkg


def test_render_roster_block_groups_by_theme_in_fixed_order(monkeypatch):
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: set())
    roster = {
        "zzz_vol_sleeve": _Row(theme="vol", edge="Vol edge", pkg="rugarch"),
        "aaa_trend_sleeve": _Row(theme="trend", edge="Trend edge", pkg="KFAS"),
    }
    block = sync_rstrat_roster.render_roster_block(roster)
    # Trend section must appear before Volatility per THEME_ORDER, regardless
    # of dict/alpha order of the input.
    assert block.index("### Trend") < block.index("### Volatility")
    assert "`aaa_trend_sleeve.R`" in block
    assert "`zzz_vol_sleeve.R`" in block


def test_render_roster_block_sorts_within_theme_alphabetically(monkeypatch):
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: set())
    roster = {
        "b_sleeve": _Row(theme="vol", edge="B edge", pkg="none (base R)"),
        "a_sleeve": _Row(theme="vol", edge="A edge", pkg="none (base R)"),
    }
    block = sync_rstrat_roster.render_roster_block(roster)
    assert block.index("a_sleeve.R") < block.index("b_sleeve.R")


def test_retired_sleeve_excluded_from_theme_section_and_listed_separately(monkeypatch):
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: {"dud_sleeve"})
    roster = {
        "dud_sleeve": _Row(theme="trend", edge="Dud edge", pkg="none (base R)"),
        "live_sleeve": _Row(theme="trend", edge="Live edge", pkg="none (base R)"),
    }
    block = sync_rstrat_roster.render_roster_block(roster)
    trend_section = block.split("### Retired")[0]
    assert "dud_sleeve" not in trend_section
    assert "live_sleeve" in trend_section
    assert "### Retired" in block
    assert "dud_sleeve.R" in block.split("### Retired")[1]


def test_null_kind_counted_separately_from_scoring_in_census(monkeypatch):
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: set())
    roster = {
        "strat_a": _Row(theme="vol", kind="strategy", edge="A", pkg="none (base R)"),
        "strat_b": _Row(theme="trend", kind="strategy", edge="B", pkg="none (base R)"),
        "null_x": _Row(theme="null", kind="null", edge="Null", pkg="none (base R)"),
    }
    block = sync_rstrat_roster.render_roster_block(roster)
    assert "2 scoring + 1 frozen-null = 3 discoverable · 0 retired." in block


def test_missing_edge_or_pkg_renders_placeholder_not_blank_cell(monkeypatch):
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: set())
    roster = {"undocumented_sleeve": _Row(theme="vol", edge="", pkg="")}
    block = sync_rstrat_roster.render_roster_block(roster)
    assert "*(undocumented)*" in block


def test_rewrite_readme_replaces_only_marked_block():
    readme = (
        "# R Strategy Suite\n\nSome intro prose.\n\n"
        f"{sync_rstrat_roster.BEGIN_MARKER}\n\nSTALE OLD CONTENT\n\n"
        f"{sync_rstrat_roster.END_MARKER}\n\n## Data Flow\n\nMore prose after.\n"
    )
    roster = {"kalman_trend": _Row(theme="trend", edge="Trend edge", pkg="KFAS")}
    updated = sync_rstrat_roster.rewrite_readme(readme, roster)
    assert "Some intro prose." in updated
    assert "More prose after." in updated
    assert "STALE OLD CONTENT" not in updated
    assert "kalman_trend.R" in updated
    assert updated.count(sync_rstrat_roster.BEGIN_MARKER) == 1
    assert updated.count(sync_rstrat_roster.END_MARKER) == 1


def test_rewrite_readme_missing_markers_raises():
    roster = {"kalman_trend": _Row(theme="trend", edge="e", pkg="p")}
    try:
        sync_rstrat_roster.rewrite_readme("# no markers here\n", roster)
        assert False, "expected SystemExit"
    except SystemExit:
        pass


def test_rewrite_readme_is_idempotent():
    readme = (
        f"prefix\n{sync_rstrat_roster.BEGIN_MARKER}\n\nold\n\n"
        f"{sync_rstrat_roster.END_MARKER}\nsuffix\n"
    )
    roster = {"kalman_trend": _Row(theme="trend", edge="e", pkg="p")}
    once = sync_rstrat_roster.rewrite_readme(readme, roster)
    twice = sync_rstrat_roster.rewrite_readme(once, roster)
    assert once == twice


def test_real_roster_toml_loads_and_renders_without_error():
    roster = sync_rstrat_roster._load_roster_rows()
    assert len(roster) >= 37
    block = sync_rstrat_roster.render_roster_block(roster)
    assert "### Retired" in block
    assert "*(undocumented)*" not in block  # every real entry should have edge+pkg filled in


def test_every_active_row_appears_in_generated_block(monkeypatch):
    # Property test: nothing active can silently vanish from the output,
    # regardless of theme/kind — this is what would have caught the
    # unknown-theme drop bug if it existed.
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: set())
    roster = sync_rstrat_roster._load_roster_rows()
    block = sync_rstrat_roster.render_roster_block(roster)
    for name in roster:
        assert f"`{name}.R`" in block


def test_meta_kind_counted_in_census_and_total(monkeypatch):
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: set())
    roster = {
        "strat_a": _Row(theme="vol", kind="strategy", edge="A", pkg="none (base R)"),
        "meta_a": _Row(theme="vol", kind="meta", edge="Meta", pkg="none (base R)"),
    }
    block = sync_rstrat_roster.render_roster_block(roster)
    assert "1 scoring + 1 meta = 2 discoverable · 0 retired." in block
    assert "meta_a.R" in block  # rendered in its theme table, not silently dropped


def test_unknown_theme_fails_closed(monkeypatch):
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: set())
    roster = {"typo_sleeve": _Row(theme="trned", edge="e", pkg="p")}  # typo'd theme
    try:
        sync_rstrat_roster.render_roster_block(roster)
        assert False, "expected SystemExit on an unrecognized theme"
    except SystemExit as exc:
        assert "trned" in str(exc)
        assert "typo_sleeve" in str(exc)


def test_table_escapes_pipe_and_newline(monkeypatch):
    monkeypatch.setattr(sync_rstrat_roster, "_retired_names", lambda: set())
    roster = {"weird_sleeve": _Row(theme="vol", edge="A | B", pkg="pkg\nwith newline")}
    block = sync_rstrat_roster.render_roster_block(roster)
    row_line = next(line for line in block.splitlines() if "weird_sleeve" in line)
    assert "A \\| B" in row_line  # the pipe is escaped, not a raw column separator
    assert "pkg with newline" in row_line  # the newline was collapsed to a space
    # exactly 3 real (unescaped) column separators + the 2 border pipes = 5
    unescaped_pipes = len(re.findall(r"(?<!\\)\|", row_line))
    assert unescaped_pipes == 4


def test_rewrite_readme_end_before_begin_raises_clean_systemexit():
    roster = {"kalman_trend": _Row(theme="trend", edge="e", pkg="p")}
    backwards = f"{sync_rstrat_roster.END_MARKER}\nstuff\n{sync_rstrat_roster.BEGIN_MARKER}\n"
    try:
        sync_rstrat_roster.rewrite_readme(backwards, roster)
        assert False, "expected SystemExit, not an unhandled ValueError"
    except SystemExit:
        pass


def test_rewrite_readme_duplicate_markers_raises():
    roster = {"kalman_trend": _Row(theme="trend", edge="e", pkg="p")}
    dup = (
        f"{sync_rstrat_roster.BEGIN_MARKER}\na\n{sync_rstrat_roster.END_MARKER}\n"
        f"{sync_rstrat_roster.BEGIN_MARKER}\nb\n{sync_rstrat_roster.END_MARKER}\n"
    )
    try:
        sync_rstrat_roster.rewrite_readme(dup, roster)
        assert False, "expected SystemExit on duplicate marker pairs"
    except SystemExit:
        pass


def test_main_refuses_empty_roster(monkeypatch, tmp_path):
    monkeypatch.setattr(sync_rstrat_roster, "_load_roster_rows", lambda: {})
    readme = tmp_path / "README.md"
    readme.write_text(f"{sync_rstrat_roster.BEGIN_MARKER}\n{sync_rstrat_roster.END_MARKER}\n")
    monkeypatch.setattr(sync_rstrat_roster, "README_PATH", readme)
    monkeypatch.setattr(sys, "argv", ["sync_rstrat_roster.py", "--check"])
    try:
        sync_rstrat_roster.main()
        assert False, "expected SystemExit on an empty roster"
    except SystemExit:
        pass
