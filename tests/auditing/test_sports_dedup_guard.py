"""Tests for sibyl.auditing.checks.runtime.check_sports_dedup_direct_callers (Phase B #10)."""

from __future__ import annotations

from pathlib import Path

from sibyl.auditing.checks.runtime import (
    _grep_sports_scanner_callers,
    check_sports_dedup_direct_callers,
)


def test_live_repo_has_no_direct_sports_scanner_callers() -> None:
    """Regression: nothing outside contract_generator.py imports the sports scanners.

    If this fails, the kalshi correlated-bet trap is back — route the call
    through contract_generator.py for proper dedup. See
    .claude/rules/kalshi-betting.md for the trap pattern.
    """
    f = check_sports_dedup_direct_callers()
    assert f.ok is True, f"direct sports-scanner callers found:\n{f.actual}"


def test_grep_returns_hits_when_outside_caller_imports(
    tmp_path: Path,
) -> None:
    """Build a fake src tree with an unauthorized caller; expect 1 hit."""
    fake_root = tmp_path / "src" / "sibyl"
    fake_root.mkdir(parents=True)
    # An unauthorized caller
    bad = fake_root / "rogue_strategy.py"
    bad.write_text(
        "from sibyl.domains.nhl.market_scanner import NHLMarketScanner\n"
        "scanner = NHLMarketScanner()\n"
        "results = scanner.scan()\n"
    )
    # contract_generator.py — authorized, should be ignored
    cg = fake_root / "contract_generator.py"
    cg.write_text("from sibyl.domains.nhl.market_scanner import NHLMarketScanner\n")
    # the scanner module itself — also ignored
    sc = fake_root / "market_scanner.py"
    sc.write_text("class NHLMarketScanner: pass\n")

    hits = _grep_sports_scanner_callers(root_dir=fake_root)
    assert len(hits) == 1
    assert "rogue_strategy.py" in str(hits[0][0])


def test_grep_skips_comment_lines(tmp_path: Path) -> None:
    """A commented-out import should NOT be flagged."""
    fake_root = tmp_path / "src" / "sibyl"
    fake_root.mkdir(parents=True)
    (fake_root / "doc_only.py").write_text(
        "# Commented mention: sibyl.domains.nhl.market_scanner import NHLMarketScanner\nx = 1\n"
    )

    hits = _grep_sports_scanner_callers(root_dir=fake_root)
    assert hits == []


def test_grep_returns_empty_when_src_dir_missing(tmp_path: Path) -> None:
    hits = _grep_sports_scanner_callers(root_dir=tmp_path / "absent")
    assert hits == []
