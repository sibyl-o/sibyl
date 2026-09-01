"""RSI launch preflight (Task 11, design §7) — the fail-open verdict
annotation that runs before any research launch command.

`scripts/rsi_launch_preflight.py` is not a package module (`scripts/` has no
`__init__.py`), so it is loaded via `importlib.util.spec_from_file_location`
— the same convention `test_rsi_a8_recompute.py` and
`test_capture_nfl_prop_ladders.py` use for the same reason.

`pending_summary`'s own pinned format
(``"N unadjudicated verdict(s): RSI-A7 TERMINAL (PR <url>), ..."``) is
already exhaustively tested at its source in
`tests/unit/monitoring/test_verdict_shepherd_tick.py::TestPendingSummary`
(shipped by Task 10a, Ruling 17). This file does not re-derive that —
it verifies the SCRIPT's own contract: read-only, and fail-open no matter
what `pending_summary` does underneath it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from sibyl.monitoring.shepherd_store import PILOT_IDENTITIES, ShepherdJob, ShepherdStore

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "rsi_launch_preflight.py"

_A7_IDENTITY = PILOT_IDENTITIES["a7"]
_PR_URL = "https://github.com/sibyl-o/sibyl/pull/9001"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rsi_launch_preflight", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _open_job(**kw: object) -> ShepherdJob:
    base: dict[str, object] = dict(
        identity=_A7_IDENTITY,
        campaign="RSI-A7",
        outcome="TERMINAL",
        pr_url=_PR_URL,
        created_at=1_000_000.0,
        paged_at=None,
        repaged_at=None,
        status="open",
    )
    base.update(kw)
    return ShepherdJob(**base)  # type: ignore[arg-type]


class TestDefaultStore:
    def test_default_store_is_the_repo_root_verdict_ledger(self) -> None:
        """Matches `sibyl.cli.monitor_cli.verdict_shepherd`'s own
        `--store-dir` default (`"data/verdict_ledger"`), resolved from this
        file's own location so the answer does not depend on cwd."""
        mod = _load()
        assert mod.DEFAULT_STORE == _REPO_ROOT / "data" / "verdict_ledger"


class TestNothingPending:
    def test_empty_store_prints_the_clean_placeholder_and_exits_zero(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        mod = _load()
        monkeypatch.setattr(mod, "DEFAULT_STORE", tmp_path / "ledger")

        assert mod.main() == 0
        assert capsys.readouterr().out.strip() == "no unadjudicated verdicts"


class TestSomethingPending:
    def test_an_open_job_is_printed_verbatim_via_pending_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        store_dir = tmp_path / "ledger"
        ShepherdStore(store_dir).append_job(_open_job())
        mod = _load()
        monkeypatch.setattr(mod, "DEFAULT_STORE", store_dir)

        assert mod.main() == 0
        out = capsys.readouterr().out.strip()
        assert out == f"1 unadjudicated verdict(s): RSI-A7 TERMINAL (PR {_PR_URL})"


class TestFailOpen:
    def test_a_raising_store_prints_the_fallback_and_still_exits_zero(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """`ShepherdStore.jobs()` reads `strict=True` (Ruling 8) — a corrupt
        ledger raises rather than silently dropping a row. `pending_summary`
        deliberately lets that propagate (its own docstring: "being
        fail-open is the CALLER's contract"); this script is that caller.
        Remove the try/except in `main()` and this test reddens on the raw
        traceback instead of the pinned fallback line (mutation: propagate
        -> reddens)."""

        def _boom(self: ShepherdStore) -> list[ShepherdJob]:
            raise RuntimeError("jobs ledger corrupt")

        monkeypatch.setattr(ShepherdStore, "jobs", _boom)
        mod = _load()
        monkeypatch.setattr(mod, "DEFAULT_STORE", tmp_path / "ledger")

        assert mod.main() == 0
        assert capsys.readouterr().out.strip() == "verdict annotation unavailable"

    def test_an_import_failure_of_verdict_shepherd_itself_still_exits_zero(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The import lives INSIDE `main()`'s try, not at module top level:
        a failure importing `sibyl.monitoring.verdict_shepherd` itself must
        not crash the preflight before its own fallback can run. Move the
        import back to module scope and this test reddens on collection
        (an uncaught ImportError) instead of the pinned fallback line."""
        mod = _load()
        monkeypatch.setattr(mod, "DEFAULT_STORE", tmp_path / "ledger")
        monkeypatch.setitem(sys.modules, "sibyl.monitoring.verdict_shepherd", None)

        assert mod.main() == 0
        assert capsys.readouterr().out.strip() == "verdict annotation unavailable"


class TestExitContract:
    def test_main_always_returns_the_int_zero_never_a_falsy_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Guards `sys.exit(main())` at the bottom of the script: a bare
        `return` (None) would still exit 0 under `sys.exit`, but pins the
        contract explicitly (`int`, not merely falsy) rather than relying
        on that coincidence."""
        mod = _load()
        monkeypatch.setattr(mod, "DEFAULT_STORE", tmp_path / "ledger")

        result = mod.main()
        assert type(result) is int
        assert result == 0
