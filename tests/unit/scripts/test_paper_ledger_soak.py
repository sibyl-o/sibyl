"""Tests for scripts/paper_ledger_soak.py — the ADR-013 phase-2 shadow soak."""

from __future__ import annotations

import importlib.util
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.learning.paper_ledger import LedgerEvent, append_event, seed_events_from_tracker
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

# Path-load the script (scripts/ isn't a package).
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "paper_ledger_soak.py"
_spec = importlib.util.spec_from_file_location("paper_ledger_soak", _SCRIPT)
assert _spec is not None and _spec.loader is not None
soak = importlib.util.module_from_spec(_spec)
sys.modules["paper_ledger_soak"] = soak
_spec.loader.exec_module(soak)

TS = datetime(2026, 5, 31, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_external_books(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point copy/live book discovery at nonexistent paths by default.

    Without this, the copy-book (default /opt/sibyl/shared/state/...) or
    live-book (default data/live_state.json) discovery could pick up a real
    file on the runner and leak an extra book into results — which broke
    test_soak_handles_multiple_books in CI. Tests that exercise those books
    override SIBYL_COPY_STATE_PATH / SIBYL_LIVE_BOOKS explicitly.
    """
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "_no_copy_state.json"))
    monkeypatch.setenv("SIBYL_LIVE_BOOKS", str(tmp_path / "_no_live_state.json") + ":crypto")


# Reuse the fake-DB shape from the paper_ledger tests via a local minimal copy.
class _FakeCursor:
    def __init__(self, store: list[dict]):
        self._store = store
        self.rowcount = 0
        self._result: list[tuple] = []

    def execute(self, sql: str, params: tuple) -> None:
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO paper_ledger_events"):
            row = dict(
                zip(
                    [
                        "domain",
                        "account",
                        "event_type",
                        "contract_id",
                        "side",
                        "quantity",
                        "price_cents",
                        "fee_cents",
                        "multiplier",
                        "realized",
                        "occurred_at",
                        "trace_id",
                        "idem",
                    ],
                    params,
                    strict=True,
                )
            )
            if any(
                r["domain"] == row["domain"]
                and r["account"] == row["account"]
                and r["idem"] == row["idem"]
                for r in self._store
            ):
                self.rowcount = 0
                return
            row["seq"] = len(self._store) + 1
            self._store.append(row)
            self.rowcount = 1
        elif s.startswith("SELECT") and "FROM paper_ledger_events" in s:
            domain, account = params
            rows = sorted(
                (r for r in self._store if r["domain"] == domain and r["account"] == account),
                key=lambda r: r["seq"],
            )
            self._result = [
                (
                    r["domain"],
                    r["account"],
                    r["event_type"],
                    r["contract_id"],
                    r["side"],
                    r["quantity"],
                    r["price_cents"],
                    r["fee_cents"],
                    r["multiplier"],
                    r["realized"],
                    r["occurred_at"],
                    r["trace_id"],
                    r["idem"],
                )
                for r in rows
            ]

    def fetchall(self) -> list[tuple]:
        return self._result

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, store):
        self._store = store

    def cursor(self):
        return _FakeCursor(self._store)


class _FakeDB:
    def __init__(self):
        self._store: list[dict] = []

    @contextmanager
    def transaction(self):
        yield _FakeConn(self._store)


def _write_checkpoint(data_dir: Path, domain: str, tracker: PnLTracker) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    tracker.save_checkpoint(data_dir / f"paper_{domain}_state.json")


def _with_account(ev: LedgerEvent, account: str) -> LedgerEvent:
    """Clone a LedgerEvent (frozen) under a different account (live/paper)."""
    import dataclasses

    return dataclasses.replace(ev, account=account)


def test_soak_ok_when_log_mirrors_live(tmp_path: Path):
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)

    db = _FakeDB()
    for ev in seed_events_from_tracker("crypto", live, TS, log=[]):
        append_event(ev, db=db)

    results = soak.run_soak(data, tolerance_cents=5, db=db)
    crypto = next(r for r in results if r["domain"] == "crypto")
    assert crypto["ok"] is True
    assert crypto["cash_delta_cents"] == 0


def test_soak_detects_drift(tmp_path: Path):
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    live.record_fill("X", Side.NO, 30, 10)  # closed → +100 realized in live
    _write_checkpoint(data, "crypto", live)

    db = _FakeDB()
    # Log MISSING the closing fill → fold diverges from live.
    append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)

    results = soak.run_soak(data, tolerance_cents=5, db=db)
    crypto = next(r for r in results if r["domain"] == "crypto")
    assert crypto["ok"] is False
    assert crypto["realized_delta_cents"] != 0


def test_soak_skips_empty_log(tmp_path: Path):
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)

    db = _FakeDB()  # no events appended
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    crypto = next(r for r in results if r["domain"] == "crypto")
    assert crypto["ok"] is True
    assert "skipped" in crypto


def test_soak_handles_multiple_books(tmp_path: Path):
    data = tmp_path / "data"
    db = _FakeDB()
    for dom in ("crypto", "nfl"):
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_fill("X", Side.YES, 50, 4)
        _write_checkpoint(data, dom, t)
        for ev in seed_events_from_tracker(dom, t, TS, log=[]):
            append_event(ev, db=db)
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    assert {r["domain"] for r in results} == {"crypto", "nfl"}
    assert all(r["ok"] for r in results)


def test_soak_corrupt_checkpoint_skipped_not_fatal(tmp_path: Path):
    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / "paper_crypto_state.json").write_text("{not valid json")
    results = soak.run_soak(data, tolerance_cents=5, db=_FakeDB())
    crypto = next(r for r in results if r["domain"] == "crypto")
    assert crypto["ok"] is True
    assert "skipped" in crypto


def _write_equities_residual_state(data_dir: Path, realized_pnl_cents: int) -> None:
    """The Alpaca residual schema — NOT a PnLTracker checkpoint."""
    import json

    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "paper_equities_state.json").write_text(
        json.dumps(
            {
                "initial_equity_cents": 2_500_000,
                "equity_cents": 2_500_000 + realized_pnl_cents,
                "realized_pnl_cents": realized_pnl_cents,
                "unrealized_pnl_cents": 0,
                "positions": {},
                "pnl_history": [],
            }
        )
    )


def test_soak_equities_residual_realized_only_ok(tmp_path: Path):
    """ADR-013 phase 3: equities book uses realized-only fold (no tracker ckpt)."""
    data = tmp_path / "data"
    _write_equities_residual_state(data, 6000)
    db = _FakeDB()
    append_event(
        LedgerEvent("equities", "adjustment", "AAPL", "", 0, 0, TS, "a1", realized_pnl_cents=5000),
        db=db,
    )
    append_event(
        LedgerEvent("equities", "adjustment", "MSFT", "", 0, 0, TS, "a2", realized_pnl_cents=1000),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    eq = next(r for r in results if r["domain"] == "equities")
    assert eq["ok"] is True
    assert eq["fold_realized_cents"] == 6000
    assert eq["live_realized_cents"] == 6000


def test_soak_equities_residual_detects_drift(tmp_path: Path):
    data = tmp_path / "data"
    _write_equities_residual_state(data, 9999)  # book says 9999 …
    db = _FakeDB()
    append_event(  # … but the log only has 5000
        LedgerEvent("equities", "adjustment", "AAPL", "", 0, 0, TS, "a1", realized_pnl_cents=5000),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    eq = next(r for r in results if r["domain"] == "equities")
    assert eq["ok"] is False
    assert eq["realized_delta_cents"] == 5000 - 9999


def test_soak_includes_copy_book(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """ADR-013 phase 3 follow-up: the copy book (outside data/) is folded too."""
    import json as _json

    data = tmp_path / "data"
    data.mkdir(parents=True)
    copy_path = tmp_path / "copy_state.json"
    copy_path.write_text(
        _json.dumps(
            {
                "initial_equity_cents": 100_000,
                "realized_pnl_cents": 700,
                "unrealized_pnl_cents": 0,
                "positions": {},
            }
        )
    )
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(copy_path))

    db = _FakeDB()
    append_event(
        LedgerEvent("copy", "adjustment", "0xA", "", 0, 0, TS, "c1", realized_pnl_cents=500),
        db=db,
    )
    append_event(
        LedgerEvent("copy", "adjustment", "0xB", "", 0, 0, TS, "c2", realized_pnl_cents=200),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    copy = next(r for r in results if r["domain"] == "copy")
    assert copy["ok"] is True
    assert copy["fold_realized_cents"] == 700


def test_soak_copy_book_detects_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import json as _json

    data = tmp_path / "data"
    data.mkdir(parents=True)
    copy_path = tmp_path / "copy_state.json"
    copy_path.write_text(
        _json.dumps({"initial_equity_cents": 100_000, "realized_pnl_cents": 9999, "positions": {}})
    )
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(copy_path))
    db = _FakeDB()
    append_event(
        LedgerEvent("copy", "adjustment", "0xA", "", 0, 0, TS, "c1", realized_pnl_cents=500),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    copy = next(r for r in results if r["domain"] == "copy")
    assert copy["ok"] is False
    assert copy["realized_delta_cents"] == 500 - 9999


def test_copy_book_mirrored_into_data_not_double_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """gmk mirrors the copy book into data/, so it's reachable by BOTH the glob
    (→ domain 'copy_trader') and the explicit path (→ domain 'copy', the
    producer's domain). Only the explicit 'copy' entry must appear — the glob
    one is spurious and would never match logged events."""
    import json as _json

    data = tmp_path / "data"
    data.mkdir(parents=True)
    state = {"initial_equity_cents": 100_000, "realized_pnl_cents": 500, "positions": {}}
    # Mirrored copy in data/ (glob would pick this up as 'copy_trader') …
    (data / "paper_copy_trader_state.json").write_text(_json.dumps(state))
    # … and the canonical explicit copy path.
    copy_path = tmp_path / "copy_state.json"
    copy_path.write_text(_json.dumps(state))
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(copy_path))

    db = _FakeDB()
    append_event(
        LedgerEvent("copy", "adjustment", "0xA", "", 0, 0, TS, "c1", realized_pnl_cents=500),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    copy_results = [r for r in results if r["domain"] in ("copy", "copy_trader")]
    # Exactly ONE copy entry, under the producer's domain 'copy'.
    assert len(copy_results) == 1
    assert copy_results[0]["domain"] == "copy"
    assert copy_results[0]["ok"] is True


def test_soak_copy_book_absent_is_fine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = tmp_path / "data"
    data.mkdir(parents=True)
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "no_such_copy.json"))
    results = soak.run_soak(data, tolerance_cents=5, db=_FakeDB())
    assert not any(r["domain"] == "copy" for r in results)


def _write_reconcile_history(
    data_dir: Path, target: str, *, clean: bool, days_ago: int = 0
) -> None:
    import json as _json
    from datetime import timedelta

    hist = data_dir / "reconciliation" / target / "_history.jsonl"
    hist.parent.mkdir(parents=True, exist_ok=True)
    # Fresh ``ts`` by default so the soak's broker-leg staleness guard
    # (BROKER_LEG_STALE_DAYS) doesn't filter it; ``days_ago`` backdates it.
    ts = datetime.now(UTC) - timedelta(days=days_ago)
    hist.write_text(
        _json.dumps(
            {
                "date": ts.strftime("%Y-%m-%d"),
                "ts": ts.isoformat(),
                "clean": clean,
                "balance_diff_cents": 0,
                "n_mismatches": 0,
            }
        )
        + "\n"
    )


def test_phase4_broker_leg_clean_keeps_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Phase 4: a clean broker reconciliation leg leaves the book ok.

    equities_alpaca was retired (2026-06-06), so register a test target to
    exercise the broker-leg compose mechanism for a hypothetical live book.
    """
    monkeypatch.setattr(soak, "_BROKER_LEG_TARGETS", {"equities": "equities_alpaca"})
    data = tmp_path / "data"
    _write_equities_residual_state(data, 5000)
    _write_reconcile_history(data, "equities_alpaca", clean=True)
    db = _FakeDB()
    append_event(
        LedgerEvent("equities", "adjustment", "AAPL", "", 0, 0, TS, "a1", realized_pnl_cents=5000),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db, include_copy_book=False)
    eq = next(r for r in results if r["domain"] == "equities")
    assert eq["ok"] is True
    assert eq["broker_leg"]["clean"] is True


def test_phase4_dirty_broker_leg_flags_book(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Phase 4: a DIRTY broker leg flags the book even when the fold matches."""
    monkeypatch.setattr(soak, "_BROKER_LEG_TARGETS", {"equities": "equities_alpaca"})
    data = tmp_path / "data"
    _write_equities_residual_state(data, 5000)
    _write_reconcile_history(data, "equities_alpaca", clean=False)
    db = _FakeDB()
    append_event(  # fold leg matches the snapshot perfectly …
        LedgerEvent("equities", "adjustment", "AAPL", "", 0, 0, TS, "a1", realized_pnl_cents=5000),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db, include_copy_book=False)
    eq = next(r for r in results if r["domain"] == "equities")
    # … but the broker leg is dirty → the three-way verdict is NOT ok.
    assert eq["ok"] is False
    assert eq["broker_leg"]["clean"] is False


def test_equities_broker_leg_retired_by_default(tmp_path: Path):
    """2026-06-06: equities_alpaca retired → equities carries NO broker leg even
    when a (now-stale, ignored) reconcile history exists on disk."""
    data = tmp_path / "data"
    _write_equities_residual_state(data, 5000)
    _write_reconcile_history(data, "equities_alpaca", clean=False)  # frozen relic
    db = _FakeDB()
    append_event(
        LedgerEvent("equities", "adjustment", "AAPL", "", 0, 0, TS, "a1", realized_pnl_cents=5000),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db, include_copy_book=False)
    eq = next(r for r in results if r["domain"] == "equities")
    assert "broker_leg" not in eq  # retired target → no compose
    assert eq["ok"] is True  # fold matches; no stale broker leg pins it red


def test_broker_leg_stale_verdict_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A reconcile verdict older than BROKER_LEG_STALE_DAYS is ignored (None) so
    a frozen row from a stopped reconcile job can't pin the soak red forever."""
    monkeypatch.setattr(soak, "_BROKER_LEG_TARGETS", {"equities": "equities_alpaca"})
    data = tmp_path / "data"
    # Fresh dirty verdict → surfaced.
    _write_reconcile_history(data, "equities_alpaca", clean=False, days_ago=0)
    assert soak._broker_leg("equities", data) is not None
    # Stale dirty verdict (5 days old) → ignored.
    _write_reconcile_history(data, "equities_alpaca", clean=False, days_ago=5)
    assert soak._broker_leg("equities", data) is None


def test_phase4_no_broker_leg_for_non_broker_book(tmp_path: Path):
    """A paper book with no broker target carries no broker_leg."""
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)
    db = _FakeDB()
    for ev in seed_events_from_tracker("crypto", live, TS, log=[]):
        append_event(ev, db=db)
    results = soak.run_soak(data, tolerance_cents=5, db=db, include_copy_book=False)
    crypto = next(r for r in results if r["domain"] == "crypto")
    assert "broker_leg" not in crypto


def test_main_returns_2_on_drift_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Exit vocabulary (2026-08-15, issue #1799 follow-up): a DETECTED drift
    exits 2, never 1. Exit 1 is reserved for a broken instrument (an unhandled
    crash — Python's natural exit code for a traceback), so ops can tell "the
    soak found a mismatch" from "the soak itself is broken" off ExecMainStatus
    alone. Pre-fix the drift path returned 1 and the sibyl-paper-ledger-soak
    unit's failure was misread as a crash."""
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    live.record_fill("X", Side.NO, 30, 10)
    _write_checkpoint(data, "crypto", live)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))

    # Patch the module's fold to use a fake DB missing the close → drift.
    db = _FakeDB()
    append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)
    orig_run = soak.run_soak
    monkeypatch.setattr(soak, "run_soak", lambda *a, **k: orig_run(data, tolerance_cents=5, db=db))

    rc = soak.main(["--json", "--no-webhook"])
    assert rc == 2, "a detection must exit 2; 1 means the instrument itself broke"


def test_main_returns_zero_when_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))

    db = _FakeDB()
    for ev in seed_events_from_tracker("crypto", live, TS, log=[]):
        append_event(ev, db=db)
    orig_run = soak.run_soak
    monkeypatch.setattr(soak, "run_soak", lambda *a, **k: orig_run(data, tolerance_cents=5, db=db))

    rc = soak.main(["--json", "--no-webhook"])
    assert rc == 0


def test_require_all_treats_skipped_as_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Phase-7 cutover gate: --require-all fails when any book has an empty log."""
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)  # checkpoint exists …
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "no_copy.json"))

    db = _FakeDB()  # … but NO events → the crypto book is "skipped"
    orig = soak.run_soak
    monkeypatch.setattr(
        soak,
        "run_soak",
        lambda *a, **k: orig(data, tolerance_cents=5, db=db, include_copy_book=False),
    )
    # Normal soak: skipped is fine → rc 0.
    assert soak.main(["--json", "--no-webhook"]) == 0
    # Cutover gate: skipped is a DETECTED gate failure → rc 2 (1 = crash only).
    assert soak.main(["--json", "--no-webhook", "--require-all"]) == 2


def test_require_all_passes_when_all_books_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "no_copy.json"))

    db = _FakeDB()
    for ev in seed_events_from_tracker("crypto", live, TS, log=[]):
        append_event(ev, db=db)
    orig = soak.run_soak
    monkeypatch.setattr(
        soak,
        "run_soak",
        lambda *a, **k: orig(data, tolerance_cents=5, db=db, include_copy_book=False),
    )
    assert soak.main(["--json", "--no-webhook", "--require-all"]) == 0


def test_default_excluded_book_is_tagged(tmp_path: Path):
    """PR-C: a default-excluded book (weather_fx) is tagged 'excluded' in results."""
    import json as _json

    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / "paper_weather_fx_state.json").write_text(
        _json.dumps({"initial_equity_cents": 100_000, "realized_pnl_cents": 0, "positions": {}})
    )
    results = soak.run_soak(data, tolerance_cents=5, db=_FakeDB(), include_copy_book=False)
    wfx = next(r for r in results if r["domain"] == "weather_fx")
    assert "excluded" in wfx
    assert "signal-only" in wfx["excluded"]


def test_require_all_passes_with_excluded_empty_book(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """PR-C: --require-all does NOT fail on an excluded book's empty log."""
    import json as _json

    data = tmp_path / "data"
    data.mkdir(parents=True)
    # excluded book (weather_fx): empty log — would normally fail --require-all.
    (data / "paper_weather_fx_state.json").write_text(
        _json.dumps({"initial_equity_cents": 100_000, "realized_pnl_cents": 0, "positions": {}})
    )
    # a matched crypto book so the rest of the gate is clean.
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "no_copy.json"))

    db = _FakeDB()
    for ev in seed_events_from_tracker("crypto", live, TS, log=[]):
        append_event(ev, db=db)
    orig = soak.run_soak
    monkeypatch.setattr(
        soak,
        "run_soak",
        lambda *a, **k: orig(
            data, tolerance_cents=5, db=db, include_copy_book=False, exclude=k.get("exclude")
        ),
    )
    # crypto matches + weather_fx excluded → cutover gate passes.
    assert soak.main(["--json", "--no-webhook", "--require-all"]) == 0


def test_require_all_custom_exclude_unblocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """PR-C: --exclude <domain> drops a book from the gate (its empty log no
    longer fails --require-all)."""
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "no_copy.json"))

    db = _FakeDB()  # NO events → crypto is "skipped"
    orig = soak.run_soak
    monkeypatch.setattr(
        soak,
        "run_soak",
        lambda *a, **k: orig(
            data, tolerance_cents=5, db=db, include_copy_book=False, exclude=k.get("exclude")
        ),
    )
    # Without exclude: crypto skipped → cutover gate fails (detection → rc 2).
    assert soak.main(["--json", "--no-webhook", "--require-all"]) == 2
    # With --exclude crypto: its empty log is no longer a failure → passes.
    assert soak.main(["--json", "--no-webhook", "--require-all", "--exclude", "crypto"]) == 0


def test_soak_live_book_folds_against_live_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """ADR-013 A1: a live book (data/live_state.json) folds against account='live'."""
    data = tmp_path / "data"
    data.mkdir(parents=True)
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("BTC", Side.YES, 60, 10)
    live.save_checkpoint(data / "live_state.json")
    monkeypatch.setenv("SIBYL_LIVE_BOOKS", str(data / "live_state.json") + ":crypto")

    db = _FakeDB()
    # Live events under account='live' (mirror the open book).
    for ev in seed_events_from_tracker("crypto", live, TS, log=[]):
        append_event(_with_account(ev, "live"), db=db)

    results = soak.run_soak(data, tolerance_cents=5, db=db, include_copy_book=False)
    live_rows = [r for r in results if r.get("account") == "live"]
    assert len(live_rows) == 1
    assert live_rows[0]["domain"] == "crypto"
    assert live_rows[0]["ok"] is True


def test_soak_live_and_paper_same_domain_dont_collide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A1 core: live + paper crypto books are separate accounts — the live
    book's drift must not be masked by paper events and vice-versa."""
    data = tmp_path / "data"
    data.mkdir(parents=True)
    # paper crypto: matched
    paper = PnLTracker(initial_equity_cents=100_000)
    paper.record_fill("BTC", Side.YES, 50, 4)
    paper.save_checkpoint(data / "paper_crypto_state.json")
    # live crypto: log will be MISSING its close → should drift
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("BTC", Side.YES, 60, 10)
    live.record_fill("BTC", Side.NO, 30, 10)  # closed +100 in live
    live.save_checkpoint(data / "live_state.json")
    monkeypatch.setenv("SIBYL_LIVE_BOOKS", str(data / "live_state.json") + ":crypto")

    db = _FakeDB()
    for ev in seed_events_from_tracker("crypto", paper, TS, log=[]):
        append_event(ev, db=db)  # account='paper'
    # live log only has the open (missing the close) → live should drift
    append_event(
        _with_account(LedgerEvent("crypto", "fill", "BTC", "yes", 10, 60, TS, "lk1"), "live"),
        db=db,
    )

    results = soak.run_soak(data, tolerance_cents=5, db=db, include_copy_book=False)
    paper_row = next(r for r in results if r["domain"] == "crypto" and r.get("account") == "paper")
    live_row = next(r for r in results if r["domain"] == "crypto" and r.get("account") == "live")
    assert paper_row["ok"] is True  # paper matched, not contaminated by live
    assert live_row["ok"] is False  # live drift surfaced independently


# --------------------------------------------------------------------------- #
# Foreign-schema ledger handling (the equities-value cohort's INTERNAL dollar
# ledger data/equities_value_<H>d_ledger.json). Regression for the production
# sibyl-paper-ledger-soak.service exit-1: that file is {cash, holdings,
# nav_history, realized_cents} — NONE of the PnLTracker keys and NOT
# realized_pnl_cents (the residual snapshot path carries that) — so it was
# mis-loaded as a PnLTracker checkpoint, raising the misleading
# "skipped (load: ... missing keys)" line and failing the --require-all gate.
# --------------------------------------------------------------------------- #
def _write_value_internal_ledger(data_dir: Path, horizon: str, realized_cents: int) -> Path:
    """Write the REAL EquitiesValueRebalanceStrategy dollar-ledger schema (see
    src/sibyl/trading/equities_value.py::_save_ledger) — deliberately NO
    realized_pnl_cents / cash_cents / day_start_equity_cents."""
    import json as _json

    data_dir.mkdir(parents=True, exist_ok=True)
    p = data_dir / f"equities_value_{horizon}_ledger.json"
    p.write_text(
        _json.dumps(
            {
                "cash": 24_800.0,
                "holdings": {
                    "AAPL": {"shares": 10.0, "entry_price": 190.0, "entry_date": "2026-05-01"}
                },
                "nav_history": [
                    {"date": "2026-06-01", "nav": 25_100.0, "cash": 24_800.0, "n_holdings": 1}
                ],
                "realized_cents": realized_cents,
                "max_holding_days": int(horizon.rstrip("d")),
                "model_dir": "models/equities_v7",
            }
        )
    )
    return p


def test_value_internal_ledger_skipped_as_foreign_schema(tmp_path: Path):
    """The strategy's private dollar ledger is recognised as a foreign schema and
    skipped CLEANLY (ok, foreign_schema) — never mis-loaded as a checkpoint."""
    data = tmp_path / "data"
    _write_value_internal_ledger(data, "60d", realized_cents=12_345)

    results = soak.run_soak(
        data,
        tolerance_cents=5,
        db=_FakeDB(),
        include_copy_book=False,
        include_live_books=False,
    )
    book = next(r for r in results if r["domain"] == "equities_value_60d")
    assert book["ok"] is True
    assert book.get("foreign_schema") is True
    assert "foreign-schema" in book["skipped"]
    # And NOT the old misleading "load: ... missing keys" pseudo-skip.
    assert "missing keys" not in book["skipped"]


def test_value_internal_ledger_does_not_drive_exit_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """End-to-end: a data dir whose only books are foreign-schema value ledgers
    must EXIT 0 — both in the production default mode AND at the --require-all
    cutover gate. This is the regression for the service exit-1."""
    data = tmp_path / "data"
    _write_value_internal_ledger(data, "30d", realized_cents=5_000)
    _write_value_internal_ledger(data, "60d", realized_cents=-2_500)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "no_copy.json"))
    monkeypatch.setenv("SIBYL_LIVE_BOOKS", str(tmp_path / "no_live.json") + ":crypto")

    # Production ExecStart (`--tolerance 5`): clean exit, no hard failure.
    assert soak.main(["--json", "--no-webhook"]) == 0
    # Cutover gate: foreign-schema clean-skips are exempt → still exit 0.
    assert soak.main(["--json", "--no-webhook", "--require-all"]) == 0


def test_corrupt_checkpoint_still_fails_require_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Detection preserved: a genuinely-unloadable PnLTracker checkpoint (NOT a
    recognised foreign schema) is still a 'skipped (load: ...)' that trips the
    --require-all gate — only the value-ledger foreign schema is exempted."""
    import json as _json

    data = tmp_path / "data"
    data.mkdir(parents=True)
    # A paper checkpoint that is neither a valid PnLTracker checkpoint nor a
    # value-ledger foreign schema (no realized_cents/holdings/nav_history).
    (data / "paper_crypto_state.json").write_text(_json.dumps({"junk": 1}))
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "no_copy.json"))
    monkeypatch.setenv("SIBYL_LIVE_BOOKS", str(tmp_path / "no_live.json") + ":crypto")

    results = soak.run_soak(
        data, tolerance_cents=5, db=_FakeDB(), include_copy_book=False, include_live_books=False
    )
    crypto = next(r for r in results if r["domain"] == "crypto")
    assert crypto.get("foreign_schema") is None  # NOT silently classified foreign
    assert "skipped" in crypto and "missing keys" in crypto["skipped"]
    # Default soak tolerates it (rc 0) but the cutover gate must still fail
    # (rc 2 — a detected gate failure, not a crash).
    assert soak.main(["--json", "--no-webhook"]) == 0
    assert soak.main(["--json", "--no-webhook", "--require-all"]) == 2


def test_corrupt_checkpoint_with_realized_cents_typo_not_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Adversarial: a corrupt checkpoint carrying the naming-adjacent
    `realized_cents` typo — even one that also happens to satisfy the foreign
    structural core ({holdings, nav_history, realized_cents}) — must NOT be
    clean-skipped as foreign while it shares ANY PnLTracker key. It has to fall
    through to the strict loader and still FAIL the --require-all gate, so the
    exact corruption the soak exists to catch is never silently swallowed."""
    import json as _json

    data = tmp_path / "data"
    data.mkdir(parents=True)
    # initial_equity_cents (a real PnLTracker key) + the typo realized_cents +
    # the full foreign core — but MISSING cash_cents/day_start_equity_cents/etc.
    corrupt = {
        "initial_equity_cents": 100_000,
        "holdings": {},
        "nav_history": [],
        "realized_cents": 500,
    }
    # Predicate-level: the tracker-key overlap wins over the foreign core.
    assert soak._is_foreign_ledger_schema(corrupt) is False
    # And the strong-signature guard: realized_cents ALONE is never foreign.
    assert soak._is_foreign_ledger_schema({"realized_cents": 500}) is False

    (data / "paper_crypto_state.json").write_text(_json.dumps(corrupt))
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    monkeypatch.setenv("SIBYL_COPY_STATE_PATH", str(tmp_path / "no_copy.json"))
    monkeypatch.setenv("SIBYL_LIVE_BOOKS", str(tmp_path / "no_live.json") + ":crypto")

    results = soak.run_soak(
        data, tolerance_cents=5, db=_FakeDB(), include_copy_book=False, include_live_books=False
    )
    crypto = next(r for r in results if r["domain"] == "crypto")
    assert crypto.get("foreign_schema") is None  # corruption NOT hidden as foreign
    assert "skipped" in crypto and "missing keys" in crypto["skipped"]
    assert soak.main(["--json", "--no-webhook"]) == 0
    assert soak.main(["--json", "--no-webhook", "--require-all"]) == 2


# ───── residual-book routing by event content (vrp −105c fix, 2026-07-12) ─────


def _write_vrp_residual_lookalike(data_dir: Path, realized_pnl_cents: int) -> None:
    """The VRP book's real schema: tracker-LOOKALIKE keys (cash_cents +
    day_start_equity_cents present) but cash NEVER moves — it is a residual
    book (equity = initial + realized + unrealized) whose producer appends
    only 'adjustment' events."""
    import json

    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "paper_vrp_state.json").write_text(
        json.dumps(
            {
                "cash_cents": 500_000,
                "day_start_equity_cents": 500_000,
                "initial_equity_cents": 500_000,
                "equity_cents": 500_000 + realized_pnl_cents,
                "realized_pnl_cents": realized_pnl_cents,
                "unrealized_pnl_cents": 0,
                "positions": {},
                "pnl_history": [],
            }
        )
    )


def test_soak_vrp_lookalike_routed_realized_only(tmp_path: Path):
    """The 2026-07-10..12 red: vrp state has cash_cents keys so the old shape
    sniff routed it to the FULL tracker fold, which debits cash on the
    adjustments the live book (by design) never mirrors into cash — pinned
    red at Δcash=-realized while realized agreed exactly. The sharpened
    discriminator (``cumulative_fees_cents``, written unconditionally by
    PnLTracker.save_checkpoint and absent from hand-rolled residual dicts)
    routes it realized-only."""
    data = tmp_path / "data"
    _write_vrp_residual_lookalike(data, -105)
    db = _FakeDB()
    append_event(
        LedgerEvent("vrp", "adjustment", "VIX-1", "", 0, 0, TS, "v1", realized_pnl_cents=-60),
        db=db,
    )
    append_event(
        LedgerEvent("vrp", "adjustment", "VIX-2", "", 0, 0, TS, "v2", realized_pnl_cents=-45),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    vrp = next(r for r in results if r["domain"] == "vrp")
    assert vrp["ok"] is True
    assert vrp["fold_realized_cents"] == -105
    assert vrp["live_realized_cents"] == -105
    # Realized-only compare: cash is out of scope for a residual book.
    assert vrp["cash_delta_cents"] == 0


def test_soak_vrp_lookalike_still_detects_realized_drift(tmp_path: Path):
    """The rerouted compare must still catch REAL drift (realized mismatch)."""
    data = tmp_path / "data"
    _write_vrp_residual_lookalike(data, -105)
    db = _FakeDB()
    append_event(  # ledger says -60 only; book claims -105
        LedgerEvent("vrp", "adjustment", "VIX-1", "", 0, 0, TS, "v1", realized_pnl_cents=-60),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    vrp = next(r for r in results if r["domain"] == "vrp")
    assert vrp["ok"] is False
    assert vrp["realized_delta_cents"] == -60 - (-105)


def test_soak_tracker_book_with_fills_keeps_full_fold(tmp_path: Path):
    """A REAL tracker book (fill/settlement events) must never be rerouted —
    cash drift on it stays a caught failure."""
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    _write_checkpoint(data, "crypto", live)
    db = _FakeDB()
    # Mixed content: one fill + one adjustment — NOT adjustment-only.
    append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)
    append_event(
        LedgerEvent("crypto", "adjustment", "X", "", 0, 0, TS, "k2", realized_pnl_cents=999),
        db=db,
    )
    results = soak.run_soak(data, tolerance_cents=5, db=db)
    crypto = next(r for r in results if r["domain"] == "crypto")
    # Full fold ran (cash compared) and the bogus adjustment shows up as drift.
    assert crypto["ok"] is False
    assert crypto["cash_delta_cents"] != 0 or crypto["realized_delta_cents"] != 0
    assert "fold_cash_cents" in crypto


def test_soak_seeded_tracker_all_adjustment_log_keeps_full_fold(tmp_path: Path):
    """Panel anti-regression (the reason routing is by CHECKPOINT SHAPE, not
    event content): a freshly-seeded REAL tracker with no open lots seeds as
    ONE adjustment — an all-adjustment log. Its cash compare must stay live;
    a cash-only corruption in that window has to be caught."""
    data = tmp_path / "data"
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    live.record_fill("X", Side.NO, 30, 10)  # flat book, realized +100
    _write_checkpoint(data, "crypto", live)

    db = _FakeDB()
    seeded = seed_events_from_tracker("crypto", live, TS, log=[])
    assert seeded and all(e.event_type == "adjustment" for e in seeded)  # the trap shape
    for ev in seeded:
        append_event(ev, db=db)

    # Corrupt ONLY cash in the checkpoint — realized stays consistent.
    import json

    ckpt = data / "paper_crypto_state.json"
    raw = json.loads(ckpt.read_text())
    raw["cash_cents"] = raw["cash_cents"] - 777
    ckpt.write_text(json.dumps(raw))

    results = soak.run_soak(data, tolerance_cents=5, db=db)
    crypto = next(r for r in results if r["domain"] == "crypto")
    # Full fold ran (shape says tracker) and the cash corruption is CAUGHT.
    assert "fold_cash_cents" in crypto
    assert crypto["ok"] is False
    assert crypto["cash_delta_cents"] == 777


class TestLedgerDriftGraduation:
    """Operator directive 2026-07-30: "make ledger drift critical once the
    fold is trusted." While the fold is a SHADOW (ADR-013 phase 2) a mismatch
    means the fold isn't trusted yet -> warning. Once
    SIBYL_PAPER_LEDGER_CANONICAL=1 the fold IS the money source-of-truth, so a
    mismatch is a books-disagree fault and pages critical. The graduation is
    now tied to the cutover flag instead of living in a comment."""

    @staticmethod
    def _fire(monkeypatch, canonical: bool):
        from unittest.mock import MagicMock

        from sibyl.monitoring import webhooks as wh

        if canonical:
            monkeypatch.setenv("SIBYL_PAPER_LEDGER_CANONICAL", "1")
        else:
            monkeypatch.delenv("SIBYL_PAPER_LEDGER_CANONICAL", raising=False)
        notifier = MagicMock()
        monkeypatch.setattr(wh.WebhookNotifier, "from_env", classmethod(lambda cls: notifier))
        soak._fire_webhook(
            [{"domain": "equities", "cash_delta_cents": 0, "realized_delta_cents": 500}]
        )
        return notifier.notify_sync.call_args

    def test_shadow_phase_stays_warning(self, monkeypatch):
        args, kwargs = self._fire(monkeypatch, canonical=False)
        assert kwargs["severity"] == "warning"
        assert "shadow" in args[1]
        assert args[2]["canonical"] is False

    def test_canonical_phase_pages_critical(self, monkeypatch):
        args, kwargs = self._fire(monkeypatch, canonical=True)
        assert kwargs["severity"] == "critical"
        assert "CANONICAL" in args[1]
        assert args[2]["canonical"] is True

    def test_registry_default_for_ledger_drift_is_critical(self):
        """The graduated severity is not an invention — it is the event
        type's registered default, which the shadow phase deliberately
        overrides downward."""
        from sibyl.monitoring.webhooks import EVENT_LEDGER_DRIFT, severity_for

        assert severity_for(EVENT_LEDGER_DRIFT) == "critical"


# ── Exit vocabulary hardening (#1799 panel round, fix 5) ─────────────────────


def test_usage_error_exits_64_not_2():
    """argparse's stock usage-error exit code is 2 — which this script's
    vocabulary reserves for DETECTION. A typo'd flag in the unit's ExecStart
    must not read as "drift detected" to any ExecMainStatus consumer; usage
    errors are remapped to 64 (BSD EX_USAGE)."""
    with pytest.raises(SystemExit) as ei:
        soak.main(["--definitely-not-a-flag"])
    assert ei.value.code == 64, (
        f"usage error exited {ei.value.code}; must be 64 — 0 is clean, "
        "2 is detection, 1 is a crash, none of which a bad flag is"
    )


def test_crash_propagates_for_exit_1(monkeypatch: pytest.MonkeyPatch):
    """1 = broken instrument, and it must stay Python's NATURAL traceback exit:
    main() may not swallow a crash into a return code (that would forge a
    detection or a clean pass). The exception propagates; the interpreter's
    exit 1 is the crash signal."""

    def _boom(*a, **k):
        raise RuntimeError("instrument broke")

    monkeypatch.setattr(soak, "run_soak", _boom)
    with pytest.raises(RuntimeError, match="instrument broke"):
        soak.main(["--json", "--no-webhook"])
