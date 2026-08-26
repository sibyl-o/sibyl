"""B-7 wiring: `sibyl monitor verdict-collect`.

CI's wiring ratchet caught verdict_collector.py and verdict_transport.py as
"tested but unwired" — correctly. They had no caller, which makes B-7 a library
nothing runs. This is the run path: a timer invokes it, it ticks once, exits.

Not a detector, so it uses plain 0/non-zero exit semantics and its unit carries
`sibyl: no-exit-contract` (see monitoring/exit_contract.py).
"""

from __future__ import annotations

from pathlib import Path


def _artifact(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


TERMINAL = '{"outcome": "terminal", "detail": "seal=abc", "at": "2026-08-21T13:08:55Z"}'


class TestVerdictCollectImpl:
    def test_dry_run_records_without_sending(self, tmp_path: Path) -> None:
        """--dry-run must still build the ledger: the operator needs to see what
        WOULD be delivered before arming a channel that pages a phone."""
        from sibyl.cli.monitor_cli import verdict_collect_impl

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        store = tmp_path / "ledger"

        rc = verdict_collect_impl(root=str(tmp_path), store_dir=str(store), dry_run=True)

        assert rc == 0
        assert (store / "verdicts.log").exists(), "the verdict must be recorded"
        assert not (store / "acks.log").exists(), "nothing was delivered, so nothing acked"

    def test_a_clean_tree_is_a_quiet_success(self, tmp_path: Path) -> None:
        from sibyl.cli.monitor_cli import verdict_collect_impl

        assert (
            verdict_collect_impl(root=str(tmp_path), store_dir=str(tmp_path / "l"), dry_run=True)
            == 0
        )

    def test_a_concurrent_run_exits_zero_not_as_a_failure(self, tmp_path: Path) -> None:
        """A timer firing while a slow tick is still going is NORMAL, not an
        error. Exiting non-zero would make systemd paint routine overlap red —
        the false-alarm shape this whole spec exists to remove."""
        from sibyl.cli.monitor_cli import verdict_collect_impl
        from sibyl.monitoring.verdict_collector import Collector
        from sibyl.monitoring.verdict_transport import TelegramTransport

        store = tmp_path / "ledger"
        holder = Collector(root=tmp_path, store_dir=store, transport=TelegramTransport())
        with holder.exclusive():
            rc = verdict_collect_impl(root=str(tmp_path), store_dir=str(store), dry_run=True)

        assert rc == 0


class TestCommandIsRegistered:
    def test_verdict_collect_appears_in_the_monitor_app(self) -> None:
        """The wiring ratchet's actual requirement: a real run path exists."""
        from sibyl.cli import monitor_app

        names = {c.name for c in monitor_app.registered_commands}

        assert "verdict-collect" in names
