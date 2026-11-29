"""scripts/wait_for_pg.py: the boot-race guard in front of PG-dependent user units."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "wait_for_pg", REPO_ROOT / "scripts" / "wait_for_pg.py"
)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["wait_for_pg"] = mod
spec.loader.exec_module(mod)


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def _connect_after(n_failures: int, clock: _Clock):
    calls = {"n": 0}

    def connect() -> None:
        calls["n"] += 1
        clock.t += 0.01
        if calls["n"] <= n_failures:
            raise OSError('connection to server at "127.0.0.1", port 5432 failed: refused')

    connect.calls = calls  # type: ignore[attr-defined]
    return connect


def test_returns_true_at_once_when_pg_is_up() -> None:
    clock, logs = _Clock(), []
    connect = _connect_after(0, clock)
    assert mod.wait_for_pg(connect=connect, clock=clock, sleep=clock.sleep, log=logs.append)
    assert connect.calls["n"] == 1
    assert logs == []


def test_waits_through_refusals_then_succeeds() -> None:
    clock, logs = _Clock(), []
    connect = _connect_after(7, clock)  # ~21 s at a 3 s interval: the 2026-11-28 boot
    assert mod.wait_for_pg(
        timeout_s=180,
        interval_s=3,
        connect=connect,
        clock=clock,
        sleep=clock.sleep,
        log=logs.append,
    )
    assert connect.calls["n"] == 8
    assert "refused" in logs[0]
    assert logs[-1].startswith("wait_for_pg: Postgres up after")


def test_gives_up_at_the_bound() -> None:
    clock, logs = _Clock(), []
    connect = _connect_after(10_000, clock)
    assert not mod.wait_for_pg(
        timeout_s=180,
        interval_s=3,
        connect=connect,
        clock=clock,
        sleep=clock.sleep,
        log=logs.append,
    )
    assert 180 <= clock.t < 181
    assert "giving up" in logs[-1]
    # First failure, then one line per 30 s, then the give-up line.
    assert len(logs) <= 9


def test_main_exit_codes(monkeypatch) -> None:
    monkeypatch.setattr(mod, "wait_for_pg", lambda **kw: True)
    assert mod.main(["--timeout", "5"]) == 0
    monkeypatch.setattr(mod, "wait_for_pg", lambda **kw: False)
    assert mod.main([]) == 1


def test_connects_with_the_application_dsn(monkeypatch) -> None:
    """Same resolution as the app: SibylDatabase.from_env()'s dsn + password."""
    import psycopg2

    from sibyl import db as sibyl_db

    monkeypatch.setenv("DB_HOST", "pg.example")
    monkeypatch.setenv("DB_PORT", "6543")
    monkeypatch.setenv("DB_PASSWORD", "pw")
    seen: dict[str, object] = {}

    class _Conn:
        def cursor(self):
            conn = self

            class _Cur:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def execute(self, q):
                    seen["query"] = q

            seen["conn"] = conn
            return _Cur()

        def close(self):
            seen["closed"] = True

    def fake_connect(dsn, password=""):
        seen["dsn"], seen["password"] = dsn, password
        return _Conn()

    monkeypatch.setattr(psycopg2, "connect", fake_connect)
    mod._connect_once()
    assert seen["dsn"] == sibyl_db.SibylDatabase.from_env().dsn
    assert "host=pg.example port=6543" in str(seen["dsn"])
    assert seen["password"] == "pw"
    assert seen["query"] == "SELECT 1"
    assert seen["closed"] is True
