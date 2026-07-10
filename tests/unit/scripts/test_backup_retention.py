"""Tests for the DB-backup release retention selector.

Contract: keep every backup-* release from the last 28 days, plus the newest
release of each calendar month for the 6 most recent distinct months beyond
that; delete the rest; never touch non-backup tags or unparseable dates.
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from backup_retention import KEEP_DAYS, KEEP_MONTHS, select_deletions  # noqa: E402


def _r(tag: str, created: str) -> dict:
    return {"tagName": tag, "createdAt": f"{created}T04:00:00Z"}


TODAY = date(2026, 7, 12)


class TestRetention:
    def test_recent_weeklies_all_kept(self) -> None:
        releases = [
            _r("backup-2026-07-12", "2026-07-12"),
            _r("backup-2026-07-05", "2026-07-05"),
            _r("backup-2026-06-28", "2026-06-28"),
            _r("backup-2026-06-21", "2026-06-21"),
        ]
        assert select_deletions(releases, TODAY) == []

    def test_older_weeklies_collapse_to_monthly_keepers(self) -> None:
        # Two May releases beyond the 28-day window: only the NEWEST survives.
        releases = [
            _r("backup-2026-07-12", "2026-07-12"),
            _r("backup-2026-05-24", "2026-05-24"),
            _r("backup-2026-05-17", "2026-05-17"),
            _r("backup-2026-05-10", "2026-05-10"),
        ]
        assert select_deletions(releases, TODAY) == [
            "backup-2026-05-10",
            "backup-2026-05-17",
        ]

    def test_monthly_keepers_cap_at_six_months(self) -> None:
        # 8 distinct old months: only the 6 newest months' keepers survive.
        months = [
            "2025-10",
            "2025-11",
            "2025-12",
            "2026-01",
            "2026-02",
            "2026-03",
            "2026-04",
            "2026-05",
        ]
        releases = [_r(f"backup-{m}-15", f"{m}-15") for m in months]
        deletions = select_deletions(releases, TODAY)
        assert deletions == ["backup-2025-10-15", "backup-2025-11-15"]
        assert KEEP_MONTHS == 6

    def test_boundary_is_inclusive_28_days(self) -> None:
        exactly = TODAY.toordinal() - KEEP_DAYS
        tag = f"backup-{date.fromordinal(exactly).isoformat()}"
        releases = [_r(tag, date.fromordinal(exactly).isoformat())]
        # Exactly-28-days-old stays in the weekly window (<=).
        assert select_deletions(releases, TODAY) == []

    def test_non_backup_tags_never_touched(self) -> None:
        releases = [
            _r("v1.0.0", "2024-01-01"),
            {"tagName": "some-release", "createdAt": "2020-01-01T00:00:00Z"},
        ]
        assert select_deletions(releases, TODAY) == []

    def test_unparseable_dates_never_deleted(self) -> None:
        releases = [{"tagName": "backup-corrupt", "createdAt": "not-a-date"}]
        assert select_deletions(releases, TODAY) == []

    def test_missed_weeks_are_harmless(self) -> None:
        # Time-based rule (panel): a 3-week outage doesn't confuse retention —
        # the sparse survivors are still classified purely by age.
        releases = [
            _r("backup-2026-07-10", "2026-07-10"),
            _r("backup-2026-05-01", "2026-05-01"),  # only May release → keeper
            _r("backup-2026-03-15", "2026-03-15"),  # only March release → keeper
        ]
        assert select_deletions(releases, TODAY) == []

    def test_total_outage_never_deletes_the_survivors(self) -> None:
        # Panel CRITICAL, refuted-and-pinned: monthly keepers are relative to
        # RELEASE dates, not today — if backups stop entirely, the newest 6
        # months' keepers survive forever; the newest backup is untouchable.
        releases = [
            _r("backup-2025-01-05", "2025-01-05"),
            _r("backup-2025-02-02", "2025-02-02"),
            _r("backup-2025-03-02", "2025-03-02"),
        ]
        # 16+ months later, everything is ancient — all three are keepers.
        assert select_deletions(releases, date(2026, 7, 12)) == []

    def test_newest_release_is_always_kept(self) -> None:
        # Whatever the mix, the most recent backup can never be selected.
        releases = [_r(f"backup-2024-{m:02d}-01", f"2024-{m:02d}-01") for m in range(1, 13)]
        deletions = select_deletions(releases, TODAY)
        assert "backup-2024-12-01" not in deletions
        assert len(deletions) == 6  # 12 ancient months → 6 keepers survive
