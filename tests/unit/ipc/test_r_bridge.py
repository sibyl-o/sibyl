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
