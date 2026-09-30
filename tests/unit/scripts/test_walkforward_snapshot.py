"""Tests for scripts/walkforward_snapshot.py."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

# Path-load the script (scripts/ isn't a package).
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "walkforward_snapshot.py"
_spec = importlib.util.spec_from_file_location("walkforward_snapshot", _SCRIPT)
assert _spec is not None and _spec.loader is not None
walkforward_snapshot = importlib.util.module_from_spec(_spec)
sys.modules["walkforward_snapshot"] = walkforward_snapshot
_spec.loader.exec_module(walkforward_snapshot)


def _write_tracker(path: Path, domains: dict[str, dict]) -> None:
    """Write a PerModelTracker-style JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "accuracy_alert_threshold": 0.40,
                "min_predictions_for_alert": 20,
                "prior_strength": 5.0,
                "domains": domains,
            }
        )
    )


def _domain_metrics(
    name: str, n: int, correct: int, brier_sum: float, alpha: float, beta: float
) -> dict:
    return {
        "domain": name,
        "n_predictions": n,
        "n_correct": correct,
        "brier_sum": brier_sum,
        "realized_pnl_cents": 0,
        "alpha": alpha,
        "beta": beta,
    }


class TestSnapshot:
    def test_appends_weekly_entry(self, tmp_path: Path) -> None:
        tracker = tmp_path / "trackers" / "nfl.json"
        _write_tracker(tracker, {"nfl": _domain_metrics("nfl", 50, 30, 12.5, 35, 25)})
        out_dir = tmp_path / "wf"
        result = walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W18")
        assert result == {"nfl": 1}
        out = json.loads((out_dir / "nfl.json").read_text())
        assert len(out) == 1
        assert out[0]["week"] == "2026-W18"
        assert out[0]["n_predictions"] == 50
        assert out[0]["accuracy"] == 0.6
        assert out[0]["brier"] == 0.25
        assert abs(out[0]["beta_posterior_mean"] - 35 / 60) < 1e-9
        # A tracker file without a book key is the pre-#2165 (c) per-domain file.
        assert out[0]["scope"] == "legacy per-domain file (frozen)"
        assert out[0]["domain"] == "nfl"

    def test_a_books_tracker_is_its_own_series(self, tmp_path: Path) -> None:
        """#2165 (c): each book has its own tracker file; two books of one domain are two
        series, each naming its book, never one merged by domain."""
        out_dir = tmp_path / "wf"
        books = ("ckpt.a.json.0123456789ab", "ckpt.b.json.ba9876543210")
        for book in books:
            tracker = tmp_path / "trackers" / f"weather@{book}.json"
            _write_tracker(tracker, {"weather": _domain_metrics("weather", 10, 6, 2.0, 7, 5)})
            walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W40")
        for book in books:
            (entry,) = json.loads((out_dir / f"weather@{book}.json").read_text())
            assert entry["scope"] == f"checkpoint book: {book}"
            assert entry["domain"] == "weather"
        assert not (out_dir / "weather.json").exists()

    def test_a_config_book_says_so(self, tmp_path: Path) -> None:
        tracker = tmp_path / "trackers" / "equities@cfg.paper_equities.toml.0123456789ab.json"
        _write_tracker(tracker, {"equities": _domain_metrics("equities", 10, 6, 2.0, 7, 5)})
        out_dir = tmp_path / "wf"
        walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W40")
        (entry,) = json.loads((out_dir / f"{tracker.stem}.json").read_text())
        assert entry["scope"] == "config book: cfg.paper_equities.toml.0123456789ab"

    def test_an_unrecognised_book_key_is_skipped_never_guessed(
        self, tmp_path: Path, caplog
    ) -> None:
        """A key this script does not know (here, round 2's never-deployed shape) is not
        labelled by a guess: it is skipped, and the log names it."""
        tracker = tmp_path / "trackers" / "weather@data__a.json.json"
        _write_tracker(tracker, {"weather": _domain_metrics("weather", 10, 6, 2.0, 7, 5)})
        out_dir = tmp_path / "wf"
        with caplog.at_level(logging.WARNING):
            result = walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W40")
        assert result == {} and not out_dir.exists()
        assert any(tracker.name in r.getMessage() for r in caplog.records)

    def test_a_tracker_not_modified_since_the_last_snapshot_is_skipped(
        self, tmp_path: Path, caplog
    ) -> None:
        """#2165 (c) round 3: a frozen file must not append a flat week. gmk's crypto.json,
        frozen since 08-28, appended W35-W39 identical. A tracker older than its series'
        last write is skipped, and the log names it and its mtime."""
        tracker = tmp_path / "trackers" / "crypto.json"
        _write_tracker(tracker, {"crypto": _domain_metrics("crypto", 50, 30, 12.5, 35, 25)})
        out_dir = tmp_path / "wf"
        walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W39")
        out_mtime = (out_dir / "crypto.json").stat().st_mtime
        os.utime(tracker, (out_mtime - 3600, out_mtime - 3600))
        with caplog.at_level(logging.INFO):
            result = walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W40")
        assert result == {"crypto": 0}
        assert [e["week"] for e in json.loads((out_dir / "crypto.json").read_text())] == [
            "2026-W39"
        ]
        assert any(
            "crypto.json" in r.getMessage() and "mtime" in r.getMessage() for r in caplog.records
        ), [r.getMessage() for r in caplog.records]

    def test_control_a_tracker_modified_since_the_last_snapshot_appends(
        self, tmp_path: Path
    ) -> None:
        tracker = tmp_path / "trackers" / "crypto.json"
        _write_tracker(tracker, {"crypto": _domain_metrics("crypto", 50, 30, 12.5, 35, 25)})
        out_dir = tmp_path / "wf"
        walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W39")
        out_mtime = (out_dir / "crypto.json").stat().st_mtime
        os.utime(tracker, (out_mtime + 3600, out_mtime + 3600))
        assert walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W40") == {"crypto": 1}

    def test_control_an_equal_mtime_is_not_stale(self, tmp_path: Path) -> None:
        """File mtimes are clock-coarse (a Linux jiffy): a tracker written in the same tick
        as the snapshot is not older than it, so a new week still appends."""
        tracker = tmp_path / "trackers" / "crypto.json"
        _write_tracker(tracker, {"crypto": _domain_metrics("crypto", 50, 30, 12.5, 35, 25)})
        out_dir = tmp_path / "wf"
        walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W39")
        out_ns = (out_dir / "crypto.json").stat().st_mtime_ns
        os.utime(tracker, ns=(out_ns, out_ns))  # exact: a float round trip can lose ns
        assert tracker.stat().st_mtime_ns == out_ns
        assert walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W40") == {"crypto": 1}

    def test_a_multi_domain_book_writes_one_series_per_domain(self, tmp_path: Path) -> None:
        """#2165 (c) round 3: a book trading two domains (the crypto_nfl shape) has one
        tracker file; each domain is its own series, named in its path and its entry."""
        book = "ckpt.x.json.0123456789ab"
        tracker = tmp_path / "trackers" / f"crypto_nfl@{book}.json"
        _write_tracker(
            tracker,
            {
                "crypto": _domain_metrics("crypto", 10, 6, 2.0, 7, 5),
                "nfl": _domain_metrics("nfl", 20, 11, 4.0, 12, 10),
            },
        )
        out_dir = tmp_path / "wf"
        result = walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W40")
        assert result == {"crypto": 1, "nfl": 1}
        for domain, n in (("crypto", 10), ("nfl", 20)):
            (entry,) = json.loads((out_dir / f"{domain}@{book}.json").read_text())
            assert (entry["domain"], entry["n_predictions"]) == (domain, n)

    def test_idempotent_within_same_week(self, tmp_path: Path) -> None:
        tracker = tmp_path / "trackers" / "nfl.json"
        _write_tracker(tracker, {"nfl": _domain_metrics("nfl", 50, 30, 12.5, 35, 25)})
        out_dir = tmp_path / "wf"
        walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W18")
        result = walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W18")
        assert result == {"nfl": 0}
        out = json.loads((out_dir / "nfl.json").read_text())
        assert len(out) == 1  # No duplicate

    def test_appends_distinct_weeks(self, tmp_path: Path) -> None:
        tracker = tmp_path / "trackers" / "nfl.json"
        _write_tracker(tracker, {"nfl": _domain_metrics("nfl", 50, 30, 12.5, 35, 25)})
        out_dir = tmp_path / "wf"
        walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W18")
        # Update the tracker (more games seen)
        _write_tracker(tracker, {"nfl": _domain_metrics("nfl", 75, 45, 18.75, 50, 30)})
        walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W19")
        out = json.loads((out_dir / "nfl.json").read_text())
        assert len(out) == 2
        assert out[0]["week"] == "2026-W18"
        assert out[1]["week"] == "2026-W19"
        assert out[1]["n_predictions"] == 75

    def test_zero_predictions_skipped(self, tmp_path: Path) -> None:
        tracker = tmp_path / "trackers" / "x.json"
        _write_tracker(tracker, {"empty": _domain_metrics("empty", 0, 0, 0.0, 5, 5)})
        out_dir = tmp_path / "wf"
        result = walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W18")
        assert result == {}
        assert not (out_dir / "empty.json").exists()

    def test_history_capped_at_104_weeks(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "wf"
        out_dir.mkdir(parents=True)
        # Pre-seed 110 weeks of history
        history = [
            {"week": f"2024-W{i:02d}", "n_predictions": 10, "brier": 0.2} for i in range(110)
        ]
        (out_dir / "nfl.json").write_text(json.dumps(history))
        tracker = tmp_path / "trackers" / "nfl.json"
        _write_tracker(tracker, {"nfl": _domain_metrics("nfl", 50, 30, 12.5, 35, 25)})
        walkforward_snapshot.snapshot_one(tracker, out_dir, week="2026-W18")
        out = json.loads((out_dir / "nfl.json").read_text())
        assert len(out) == 104  # Capped


class TestIsoWeek:
    def test_iso_week_format(self) -> None:
        # 2026-05-04 is a Monday → ISO week 19
        dt = datetime(2026, 5, 4, tzinfo=UTC)
        assert walkforward_snapshot._iso_week(dt) == "2026-W19"

    def test_iso_week_zero_padded(self) -> None:
        dt = datetime(2026, 1, 5, tzinfo=UTC)  # Mon of W02
        assert walkforward_snapshot._iso_week(dt) == "2026-W02"


class TestMain:
    def test_no_tracker_dir_returns_zero(self, tmp_path: Path) -> None:
        rc = walkforward_snapshot.main(
            [
                "--tracker-dir",
                str(tmp_path / "missing"),
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0

    def test_processes_multiple_trackers(self, tmp_path: Path) -> None:
        tracker_dir = tmp_path / "trackers"
        out_dir = tmp_path / "out"
        _write_tracker(
            tracker_dir / "nhl.json",
            {"nhl": _domain_metrics("nhl", 100, 55, 25.0, 60, 50)},
        )
        _write_tracker(
            tracker_dir / "mlb.json",
            {"mlb": _domain_metrics("mlb", 80, 45, 20.0, 50, 40)},
        )
        rc = walkforward_snapshot.main(
            [
                "--tracker-dir",
                str(tracker_dir),
                "--output-dir",
                str(out_dir),
                "--week",
                "2026-W18",
            ]
        )
        assert rc == 0
        assert (out_dir / "nhl.json").exists()
        assert (out_dir / "mlb.json").exists()
