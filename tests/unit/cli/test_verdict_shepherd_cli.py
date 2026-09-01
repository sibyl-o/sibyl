"""Task 10b: `sibyl monitor verdict-shepherd` — the CLI entry + the 0/42/1
exit-contract mapping.

`verdict_shepherd_impl` is a thin wrapper: the tick's own semantics (writer-
first ordering, containment, one-draft-per-tick, ...) are Task 10a's
`test_verdict_shepherd_tick.py`. This file tests exactly the CLI's job —
mapping a `TickStats` (or an exception `tick` itself did not contain) onto
the exit code the systemd unit blesses — the same way `test_doctor_cli.py`
substitutes `all_probes` at the CLI's own call-time reference instead of
re-running real probes.

`tick` is imported LOCALLY inside `verdict_shepherd_impl` (matching
`verdict_collect_impl`'s existing style), so it must be patched at its
SOURCE — `sibyl.monitoring.verdict_shepherd.tick` — not at
`sibyl.cli.monitor_cli`; the local `from ... import tick` re-reads the
module attribute at call time, so a patch applied before `_invoke` takes
effect.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from sibyl.cli import app as root_app
from sibyl.monitoring.verdict_shepherd import TickStats

# All-zero stats sans the one field a test cares about, so every truth-table
# case only has to spell out what actually differs.
_ZERO = dict(
    polled_rows=0,
    eligible=0,
    prs=0,
    refreshed=0,
    pages=0,
    repages=0,
    parse_errors=0,
    errors=0,
    max_stage_latency_s=None,
)


def _stats(**overrides: Any) -> TickStats:
    return TickStats(**{**_ZERO, **overrides})


def _invoke(args: list[str]):
    return CliRunner().invoke(root_app, ["monitor", "verdict-shepherd", *args])


def _patched(monkeypatch: pytest.MonkeyPatch, fn):
    """Substitute `tick` at its own module — the CLI's patchable reference,
    same idiom `test_doctor_cli.py` uses for `all_probes`."""
    monkeypatch.setattr("sibyl.monitoring.verdict_shepherd.tick", fn)


class TestExitContractTruthTable:
    """The global-constraints truth table, pinned one row per test:

    0  = clean tick, nothing staged
    42 = detection -- a PR staged, a confirmed page, or a parse-error row
    1  = breakage -- contained errors, OR an exception `tick` propagates
    """

    def test_clean_tick_exits_zero(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats())

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 0, result.output

    def test_a_staged_pr_exits_42(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats(prs=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 42, result.output

    def test_a_confirmed_page_exits_42(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats(pages=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 42, result.output

    def test_a_confirmed_repage_exits_42(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats(repages=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 42, result.output

    def test_a_parse_error_row_exits_42(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats(parse_errors=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 42, result.output

    def test_contained_errors_alone_exit_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats(errors=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 1, result.output

    def test_errors_and_detection_together_exit_one_not_42(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Breakage outranks detection (`TickStats.detected`'s own docstring,
        quoted verbatim in the exit contract): a tick that BOTH staged a PR
        AND hit a contained error must still exit 1, not 42."""
        _patched(monkeypatch, lambda *a, **kw: _stats(prs=1, pages=1, errors=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 1, result.output

    def test_an_uncaught_tick_exception_exits_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """`tick`'s own body can still raise past its internal containment
        (see `TestLock::test_the_lock_is_released_when_the_tick_body_raises`
        in `test_verdict_shepherd_tick.py`) -- e.g. a pack/gh/transport call
        that escapes every per-phase `try/except`. The CLI is the outermost
        boundary and must map that to 1, not crash uncaught."""

        def _boom(*a: object, **kw: object) -> TickStats:
            raise RuntimeError("injected pack/gh/transport failure")

        _patched(monkeypatch, _boom)

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 1, result.output

    def test_mutation_return_zero_on_a_detection_would_redden_this_suite(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Not a real code path -- a literal enactment of the brief's named
        mutation ('return 0 on a detection -> reddens'), so the claim is
        checked rather than asserted. If `verdict_shepherd_impl` collapsed
        its branch to an unconditional `return 0`, THIS assertion (and
        `test_a_staged_pr_exits_42` etc. above) would fail."""
        _patched(monkeypatch, lambda *a, **kw: _stats(prs=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code != 0


class TestAllowlistResolution:
    def test_allowlist_tokens_resolve_via_pilot_identities(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from sibyl.monitoring.shepherd_store import PILOT_IDENTITIES

        seen: dict[str, Any] = {}

        def _capture(*a: object, **kw: object) -> TickStats:
            seen["allowlist"] = kw.get("allowlist")
            return _stats()

        _patched(monkeypatch, _capture)

        result = _invoke(
            [
                "--root",
                str(tmp_path),
                "--store-dir",
                str(tmp_path / "l"),
                "--allowlist",
                "a7,a8",
            ]
        )

        assert result.exit_code == 0, result.output
        assert seen["allowlist"] == {PILOT_IDENTITIES["a7"], PILOT_IDENTITIES["a8"]}

    def test_an_unknown_allowlist_token_fails_loud_without_ticking(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        called = False

        def _should_not_run(*a: object, **kw: object) -> TickStats:
            nonlocal called
            called = True
            return _stats()

        _patched(monkeypatch, _should_not_run)

        result = _invoke(
            [
                "--root",
                str(tmp_path),
                "--store-dir",
                str(tmp_path / "l"),
                "--allowlist",
                "a7,not-a-real-identity",
            ]
        )

        assert result.exit_code == 1, result.output
        assert not called, "an unresolvable token must fail before tick is ever called"

    def test_general_passes_an_unrestricted_allowlist(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        seen: dict[str, Any] = {}

        def _capture(*a: object, **kw: object) -> TickStats:
            seen["allowlist"] = kw.get("allowlist")
            return _stats()

        _patched(monkeypatch, _capture)

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l"), "--general"])

        assert result.exit_code == 0, result.output
        assert seen["allowlist"] is None

    def test_no_flags_at_all_admits_nothing_and_never_calls_tick_with_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The safe default: no `--allowlist`, no `--general` -> an EMPTY
        allowlist (admits nothing), never `None` (unrestricted)."""
        seen: dict[str, Any] = {}

        def _capture(*a: object, **kw: object) -> TickStats:
            seen["allowlist"] = kw.get("allowlist")
            return _stats()

        _patched(monkeypatch, _capture)

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 0, result.output
        assert seen["allowlist"] == set()

    def test_general_wins_over_a_non_empty_allowlist(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """`--general` short-circuits allowlist resolution entirely (the `if
        general: ... else: ...` in `verdict_shepherd_impl` never even looks
        at `--allowlist` once `--general` is set) -- passing BOTH still
        resolves to `None`, not the token set. The behavior already existed;
        this pins it."""
        seen: dict[str, Any] = {}

        def _capture(*a: object, **kw: object) -> TickStats:
            seen["allowlist"] = kw.get("allowlist")
            return _stats()

        _patched(monkeypatch, _capture)

        result = _invoke(
            [
                "--root",
                str(tmp_path),
                "--store-dir",
                str(tmp_path / "l"),
                "--allowlist",
                "a7,a8",
                "--general",
            ]
        )

        assert result.exit_code == 0, result.output
        assert seen["allowlist"] is None


class TestPendingFlag:
    def test_pending_prints_the_summary_and_exits_zero_without_ticking(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        called = False

        def _should_not_run(*a: object, **kw: object) -> TickStats:
            nonlocal called
            called = True
            return _stats(prs=1)  # would be 42 if this ever ran

        _patched(monkeypatch, _should_not_run)
        monkeypatch.setattr(
            "sibyl.monitoring.verdict_shepherd.pending_summary",
            lambda *, store_dir, allowlist=None: (
                "1 unadjudicated verdict(s): RSI-A7 TERMINAL (no PR yet)"
            ),
        )

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l"), "--pending"])

        assert result.exit_code == 0, result.output
        assert "RSI-A7 TERMINAL" in result.output
        assert not called

    def test_pending_with_nothing_outstanding_prints_the_clean_placeholder(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            "sibyl.monitoring.verdict_shepherd.pending_summary",
            lambda *, store_dir, allowlist=None: None,
        )

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l"), "--pending"])

        assert result.exit_code == 0, result.output
        assert "no unadjudicated verdicts" in result.output

    def test_pending_with_a_corrupted_ledger_exits_one_cleanly(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """`pending_summary`'s own docstring: "It MAY raise (a corrupt ledger
        is not something to paper over); being fail-open is the CALLER's
        contract" -- the CLI is that caller. Must print one line and exit 1,
        never an uncaught traceback out of the CliRunner invocation."""

        def _corrupt(*, store_dir: object, allowlist: object = None) -> str | None:
            raise ValueError("corrupt verdicts.log at row 41")

        monkeypatch.setattr("sibyl.monitoring.verdict_shepherd.pending_summary", _corrupt)

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l"), "--pending"])

        assert result.exit_code == 1, result.output
        # A clean `typer.Exit(1)` surfaces as `SystemExit` in CliRunner's own
        # `result.exception` (that's normal exit-code plumbing, not a crash);
        # what must NOT happen is the injected `ValueError` itself leaking
        # past `verdict_shepherd_impl`'s try/except uncaught.
        assert not isinstance(result.exception, ValueError), (
            f"the ValueError must be caught inside verdict_shepherd_impl, not "
            f"propagate to the CLI runner uncaught, got {result.exception!r}"
        )
        assert "corrupt verdicts.log at row 41" in result.output


class TestPendingIsNotSilentlyFilteredByTheActingDefault:
    """Panel F8, CN-8 (Ruling 24). `--allowlist`'s default is `""`, which
    resolves to the EMPTY SET — fail-closed, and right for ACTING. The
    read-only report inherited it, so `eligible()` excluded every identity and
    a bare `--pending` printed "no unadjudicated verdicts" on a store holding
    a live A7 TERMINAL row (probed: E10). A preflight that reports nothing
    pending when something IS pending is the #2010 silence class this whole
    component exists to remove — and it disagreed with its own sibling,
    `scripts/rsi_launch_preflight.py`, which calls `pending_summary` with the
    `allowlist=None` default.
    """

    @staticmethod
    def _seed_a7(store_dir: Path) -> None:
        from sibyl.monitoring.shepherd_store import PILOT_IDENTITIES
        from sibyl.monitoring.verdict_ledger import Verdict
        from sibyl.monitoring.verdict_store import VerdictStore

        run, attempt, kind, sha = PILOT_IDENTITIES["a7"]
        store_dir.mkdir(parents=True, exist_ok=True)
        VerdictStore(store_dir / "verdicts.log", store_dir / "acks.log").append_verdict(
            Verdict(
                source="data/research/rsi_run4_a7/derivation_report.json",
                run=run,
                attempt=attempt,
                kind=kind,
                outcome="TERMINAL",
                actionable=True,
                headline="derivation TERMINAL — terminal_non_powerable",
                content_sha256=sha,
            ),
            at=1_000_000.0,
        )

    def test_bare_pending_reports_the_live_a7_row(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "ledger"
        self._seed_a7(store_dir)

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(store_dir), "--pending"])

        assert result.exit_code == 0, result.output
        assert "no unadjudicated verdicts" not in result.output
        assert "RSI-A7 TERMINAL" in result.output

    def test_bare_pending_names_the_acting_filter_so_the_two_are_never_confused(
        self, tmp_path: Path
    ) -> None:
        store_dir = tmp_path / "ledger"
        self._seed_a7(store_dir)

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(store_dir), "--pending"])

        assert "acting filter" in result.output
        assert "would act on NOTHING" in result.output

    def test_an_explicit_allowlist_still_filters_the_report(self, tmp_path: Path) -> None:
        """The fix widens the DEFAULT, never the explicit request: an operator
        who names tokens gets a report scoped to them."""
        store_dir = tmp_path / "ledger"
        self._seed_a7(store_dir)

        listed = _invoke(
            [
                "--root",
                str(tmp_path),
                "--store-dir",
                str(store_dir),
                "--allowlist",
                "a7",
                "--pending",
            ]
        )
        filtered_out = _invoke(
            [
                "--root",
                str(tmp_path),
                "--store-dir",
                str(store_dir),
                "--allowlist",
                "a8",
                "--pending",
            ]
        )

        assert "RSI-A7 TERMINAL" in listed.output
        assert "acting filter: --allowlist a7" in listed.output
        assert "no unadjudicated verdicts" in filtered_out.output
        assert filtered_out.exit_code == 0

    def test_general_pending_is_unrestricted_and_says_so(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "ledger"
        self._seed_a7(store_dir)

        result = _invoke(
            ["--root", str(tmp_path), "--store-dir", str(store_dir), "--general", "--pending"]
        )

        assert "RSI-A7 TERMINAL" in result.output
        assert "acting filter: none (--general)" in result.output

    def test_the_report_allowlist_is_none_unless_tokens_are_named(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The plumbing behind the observable above: `None` means "report
        everything", and an empty SET means "report nothing" — the two are one
        keystroke apart and were silently swapped."""
        seen: list[object] = []

        def _spy(*, store_dir: object, allowlist: object = None) -> str | None:
            seen.append(allowlist)
            return None

        monkeypatch.setattr("sibyl.monitoring.verdict_shepherd.pending_summary", _spy)

        _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l"), "--pending"])
        _invoke(
            [
                "--root",
                str(tmp_path),
                "--store-dir",
                str(tmp_path / "l"),
                "--allowlist",
                "a7",
                "--pending",
            ]
        )

        assert seen[0] is None, "a bare --pending must not inherit the acting fail-closed set"
        assert seen[1] is not None and len(seen[1]) == 1  # type: ignore[arg-type]


class TestUndeliveredDetectionIsVisible:
    """Panel F8, CN-9. `page()` returns False when the transport declines
    (`TelegramTransport.send` swallows every failure and never raises), and
    that path stamps nothing, counts no page, and counts no ERROR. With
    `prs=1` the tick is still `detected`, so it exits 42 — which the unit
    BLESSES (`SuccessExitStatus=42`), so `OnFailure` never fires. The stats
    line reads `prs=1 pages=0 errors=0` every 15 minutes for the length of a
    Telegram outage, with every unit green."""

    def test_a_staged_pr_with_no_page_says_so_on_stdout(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats(prs=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 42, result.output
        assert "DETECTION NOT DELIVERED" in result.output

    def test_a_parse_error_with_no_page_says_so_too(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats(parse_errors=1, polled_rows=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert "DETECTION NOT DELIVERED" in result.output

    def test_a_delivered_detection_is_quiet(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats(prs=1, pages=1))

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert result.exit_code == 42, result.output
        assert "DETECTION NOT DELIVERED" not in result.output

    def test_a_clean_tick_is_quiet(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _patched(monkeypatch, lambda *a, **kw: _stats())

        result = _invoke(["--root", str(tmp_path), "--store-dir", str(tmp_path / "l")])

        assert "DETECTION NOT DELIVERED" not in result.output


class TestCommandIsRegistered:
    def test_verdict_shepherd_appears_in_the_monitor_app(self) -> None:
        from sibyl.cli import monitor_app

        names = {c.name for c in monitor_app.registered_commands}

        assert "verdict-shepherd" in names
