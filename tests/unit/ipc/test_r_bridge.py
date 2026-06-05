"""RBridge ↔ R worker integration (ADR-008).

Exercises the real warm ``Rscript`` worker end-to-end: ping, EVT tail-risk fit,
handler-error survival, restart-on-crash. Skips when R / ``evd`` / ``jsonlite``
are unavailable (tries renv first, then a vanilla user-library invocation). The
pure-Python fallback behaviour is covered (without R) by
tests/unit/risk/test_tail_risk_rbridge.py.
"""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.ipc import r_bridge

# Spawning the real warm Rscript worker (R startup + library load) legitimately
# exceeds the global 30s pytest-timeout when the 8-runner CI pool is saturated
# (these were recurring load-induced timeout flakes). A real hang still trips at 120s.
pytestmark = pytest.mark.timeout(120)


def _make_bridge() -> r_bridge.RBridge:
    try:
        r_bridge.rscript_path()
    except r_bridge.RWorkerUnavailable:
        pytest.skip("Rscript not on PATH")
    # Try renv (prod), then vanilla (dev user library), else skip.
    for vanilla in (False, True):
        br = r_bridge.RBridge(vanilla=vanilla)
        try:
            br.ping()
            return br
        except r_bridge.RWorkerError:
            br.close()
    pytest.skip("R worker can't start — evd/jsonlite missing (renv not restored?)")


@pytest.fixture
def rb():
    br = _make_bridge()
    try:
        yield br
    finally:
        br.close()


def test_request_skips_renv_banner_preamble(monkeypatch) -> None:
    """The renv activation banner on stdout must not break JSON parsing.

    Under renv, R prints an activation banner to stdout on the first request;
    it contaminated the JSON channel so every t-copula call failed and Risk Lens
    fell back to Gaussian-only. request() must read past non-JSON preamble lines.
    Hermetic — no real R needed.
    """
    from unittest.mock import MagicMock

    class _FakeStdout:
        def __init__(self, lines):
            self._lines = list(lines)

        def readline(self):
            return self._lines.pop(0) if self._lines else ""

    proc = MagicMock()
    proc.stdin = MagicMock()
    proc.stdout = _FakeStdout(
        [
            "- Project '/home/sibyl/sibyl' loaded. [renv 1.0.3]\n",  # banner noise
            '{"id": 1, "result": {"nu": 13725.12, "n": 120, "d": 4}}\n',
        ]
    )

    import threading

    br = r_bridge.RBridge.__new__(r_bridge.RBridge)
    br._lock = threading.Lock()
    br._restart_limit = 2
    br._next_id = 0
    br._ever_ok = False
    br._unavailable = False
    monkeypatch.setattr(br, "_ensure_proc", lambda: proc, raising=False)
    monkeypatch.setattr(br, "_kill_proc", lambda: None, raising=False)
    # select() reports stdout ready immediately.
    monkeypatch.setattr(r_bridge.select, "select", lambda *a, **k: ([proc.stdout], [], []))

    result = br.request("fit_copula", {"x": [1, 2, 3]})
    assert result == {"nu": 13725.12, "n": 120, "d": 4}


def test_ping(rb) -> None:
    p = rb.ping()
    assert p["pong"] is True
    assert "fit_evt" in p["methods"]


def test_fit_evt(rb) -> None:
    rng = np.random.default_rng(11)
    losses = (rng.pareto(3.0, size=400) * 100).tolist()
    res = rb.fit_evt(losses, quantile=0.95, threshold_quantile=0.90)
    # ES >= VaR >= threshold for a heavy tail.
    assert res["cvar"] > res["var"] > res["threshold"]
    assert res["n_exceedances"] >= 10
    # The shape CI scipy can't give (None only if fpot's Hessian failed).
    if res["shape_ci_lo"] is not None and res["shape_ci_hi"] is not None:
        assert res["shape_ci_lo"] < res["shape"] < res["shape_ci_hi"]


def test_ping_advertises_threadc_methods(rb) -> None:
    p = rb.ping()
    for m in ("fit_copula", "fit_cointegration"):
        assert m in p["methods"]
    # Availability flags are present (False until renv::install on the host).
    assert "copula_available" in p
    assert "urca_available" in p


def test_fit_copula(rb) -> None:
    if not rb.ping().get("copula_available"):
        pytest.skip("R 'copula' not installed (gmk-only after renv::install)")
    rng = np.random.default_rng(3)
    base = rng.standard_normal((300, 1))
    m = np.hstack(
        [base + rng.standard_normal((300, 1)) * 0.3, base + rng.standard_normal((300, 1)) * 0.3]
    )
    res = rb.fit_copula(m.tolist())
    assert 2.0 < res["nu"] < 500.0  # finite df; correlated data → not pathological
    assert res["d"] == 2


def test_fit_cointegration(rb) -> None:
    if not rb.ping().get("urca_available"):
        pytest.skip("R 'urca' not installed (gmk-only after renv::install)")
    rng = np.random.default_rng(5)
    s2 = np.cumsum(rng.standard_normal(200))  # random walk (I(1))
    s1 = 1.5 * s2 + rng.standard_normal(200) * 0.5  # cointegrated, hedge ratio ~1.5
    res = rb.fit_cointegration(s1.tolist(), s2.tolist())
    assert abs(res["hedge_ratio"] - 1.5) < 0.3
    assert res["cointegrated"] is True  # stationary residuals → reject unit root


def test_handler_error_does_not_kill_worker(rb) -> None:
    with pytest.raises(r_bridge.RWorkerError):
        rb.request("bogus_method")
    # Worker must survive a handler error.
    assert rb.ping()["pong"] is True


def test_restart_on_crash(rb) -> None:
    rb.ping()
    assert rb._proc is not None
    rb._proc.kill()
    rb._proc.wait()
    assert rb.ping()["pong"] is True  # transparently restarted


def _hermetic_bridge(readline_fn, restart_limit=3, ever_ok=False):
    """Build an RBridge with no real R: a fake proc whose stdout.readline is
    ``readline_fn``. Returns (bridge, spawn_counter) — spawn_counter['n'] counts
    _ensure_proc calls so a test can assert how many times the worker was spawned.
    """
    import threading
    from unittest.mock import MagicMock

    spawns = {"n": 0}
    proc = MagicMock()
    proc.stdin = MagicMock()
    proc.stdout = MagicMock()
    proc.stdout.readline = readline_fn

    br = r_bridge.RBridge.__new__(r_bridge.RBridge)
    br._lock = threading.Lock()
    br._restart_limit = restart_limit
    br._next_id = 0
    br._ever_ok = ever_ok
    br._unavailable = False

    def _ensure():
        spawns["n"] += 1
        return proc

    br._ensure_proc = _ensure  # type: ignore[method-assign]
    br._kill_proc = lambda: None  # type: ignore[method-assign]
    return br, spawns, proc


def test_startup_death_fails_fast_and_latches(monkeypatch) -> None:
    """#758: a worker that dies before EVER succeeding must NOT burn the full
    restart budget — one spawn, then latch unavailable. (The 3x re-spawn of a
    dead R env is what amplified into the 60s test-timeout.)"""
    br, spawns, proc = _hermetic_bridge(lambda: "")  # stdout closed immediately
    monkeypatch.setattr(r_bridge.select, "select", lambda *a, **k: ([proc.stdout], [], []))

    with pytest.raises(r_bridge.RWorkerError):
        br.request("ping")
    assert br._unavailable is True
    assert spawns["n"] == 1, "fail-fast: exactly one spawn, not restart_limit"

    # Subsequent calls short-circuit WITHOUT spawning again.
    with pytest.raises(r_bridge.RWorkerError):
        br.request("ping")
    assert spawns["n"] == 1


def test_death_after_success_still_retries(monkeypatch) -> None:
    """A worker that crashes AFTER a successful exchange is treated as transient:
    it keeps the full restart budget and does NOT latch (preserves
    test_restart_on_crash semantics under the new fail-fast path)."""
    state = {"calls": 0}

    def readline():
        state["calls"] += 1
        # First spawn's read → dead; after respawn → valid JSON.
        if state["calls"] == 1:
            return ""
        return '{"id": 1, "result": {"pong": true}}\n'

    br, spawns, proc = _hermetic_bridge(readline, ever_ok=True)
    monkeypatch.setattr(r_bridge.select, "select", lambda *a, **k: ([proc.stdout], [], []))

    assert br.request("ping") == {"pong": True}
    assert br._unavailable is False
    assert spawns["n"] == 2, "retried once after the transient death"


def test_get_rbridge_returns_none_after_worker_latches(monkeypatch) -> None:
    """Once a request latches the singleton unavailable, get_rbridge() promotes it
    to the process-wide flag and returns None so re-fetching callers skip R."""
    br = r_bridge.RBridge.__new__(r_bridge.RBridge)
    br._unavailable = True
    monkeypatch.setattr(r_bridge, "_default_rbridge", br, raising=False)
    monkeypatch.setattr(r_bridge, "_rbridge_unavailable", False, raising=False)

    assert r_bridge.get_rbridge() is None
    assert r_bridge._rbridge_unavailable is True  # promoted


def test_get_rbridge_none_when_rscript_absent(monkeypatch) -> None:
    """get_rbridge() fail-soft: returns None (not raising) when R is unavailable,
    so every R-stats caller degrades to its NumPy/scipy fallback. No real R needed."""
    # Reset the process-wide singleton so this is deterministic regardless of order
    # (monkeypatch restores both at teardown).
    monkeypatch.setattr(r_bridge, "_default_rbridge", None, raising=False)
    monkeypatch.setattr(r_bridge, "_rbridge_unavailable", False, raising=False)
    monkeypatch.setenv("SIBYL_RSCRIPT_BIN", "/nonexistent/path/to/Rscript")
    assert r_bridge.get_rbridge() is None
    assert r_bridge.get_rbridge() is None  # cached unavailable, still None
