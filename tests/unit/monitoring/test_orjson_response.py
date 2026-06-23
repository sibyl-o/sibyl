"""W2-1 (XC-LOG-01): in-repo orjson response class — no ORJSONResponse deprecation.

The dashboard app previously set ``default_response_class=ORJSONResponse``.
fastapi 0.137 decorates that class ``@deprecated``, so every JSON response emitted
a ``FastAPIDeprecationWarning`` — a structural prod log flood (1 request → 1
warning). The app now uses an in-repo ``_OrjsonResponse(JSONResponse)`` with the
identical orjson serialization (NaN/Infinity → null, numpy-scalar support).

Fixture pattern mirrors test_w2t6_charts.py / test_portal_audit_2026-05-02.py.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project tree exercised by the app factory."""
    (tmp_path / "data" / "audit").mkdir(parents=True)
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "data" / "recommendations").mkdir(parents=True)
    (tmp_path / "data" / "research" / "voice_notes").mkdir(parents=True)
    (tmp_path / "data" / "research" / "photo_notes").mkdir(parents=True)
    (tmp_path / "data" / "research" / "scrape").mkdir(parents=True)
    (tmp_path / "data" / "llm_reports").mkdir(parents=True)
    (tmp_path / "data" / "equities").mkdir(parents=True)
    (tmp_path / "data" / "portal").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """Auth-disabled TestClient — PG patched to None (unit isolation)."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    monkeypatch.setattr(
        "sibyl.monitoring.decision_support._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        _reset_scraper_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_scraper_rate_limit()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


def _default_response_cls(client):
    """Unwrap fastapi's DefaultPlaceholder around ``default_response_class``."""
    rc = client.app.router.default_response_class
    return getattr(rc, "value", rc)


def test_default_response_class_is_not_deprecated_orjson(client):
    """Deterministic guard: the app must use the in-repo class, not ORJSONResponse.

    This fails on the old code (whose class is the now-deprecated ORJSONResponse)
    independent of fastapi version or warning-dedup behavior.
    """
    cls = _default_response_cls(client)
    assert cls.__name__ == "_OrjsonResponse"
    assert cls.__name__ != "ORJSONResponse"


def test_no_orjson_deprecation_warning_on_request(client):
    """A JSON request must not emit an ORJSONResponse deprecation warning.

    ``simplefilter('always')`` defeats Python's per-location warning dedup so the
    warning would be recorded if it fired (it does under fastapi 0.137 on the old
    ORJSONResponse path).
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        resp = client.get("/health")
    assert resp.status_code == 200
    offenders = [w for w in caught if "ORJSONResponse" in str(w.message)]
    assert not offenders, (
        f"ORJSONResponse deprecation warning(s) fired: {[str(w.message) for w in offenders]}"
    )


def test_orjson_serialization_nan_and_numpy(client):
    """The in-repo class preserves the ORJSONResponse behavior: NaN→null + numpy."""
    cls = _default_response_cls(client)
    # JSONResponse.__init__ invokes render() and stores the bytes on .body.
    nan_body = cls(content={"x": float("nan")}).body
    assert json.loads(nan_body) == {"x": None}  # orjson coerces NaN → null

    inf_body = cls(content={"y": float("inf")}).body
    assert json.loads(inf_body) == {"y": None}  # and Infinity → null

    np = pytest.importorskip("numpy")
    num_body = cls(content={"n": np.int64(5)}).body
    assert json.loads(num_body) == {"n": 5}  # OPT_SERIALIZE_NUMPY
