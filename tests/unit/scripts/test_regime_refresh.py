"""Unit test: scripts/regime_refresh.py persists a RegimeState snapshot."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "regime_refresh",
    Path(__file__).resolve().parents[3] / "scripts" / "regime_refresh.py",
)
assert spec is not None and spec.loader is not None
regime_refresh = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(regime_refresh)
except ImportError as exc:  # noqa: BLE001
    pytest.skip(f"regime_refresh import failed: {exc}", allow_module_level=True)


def _write_synthetic_prices(path: Path, n: int = 400) -> None:
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq

    rng = np.random.default_rng(42)
    returns = rng.normal(0.0005, 0.01, size=n)
    prices = 100.0 * np.exp(np.cumsum(returns))
    table = pa.table({"close": prices.tolist()})
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)


def test_regime_refresh_persists_snapshot(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow")
    pytest.importorskip("numpy")

    # Lay down a synthetic BTC price series
    _write_synthetic_prices(tmp_path / "crypto" / "BTC_1d.parquet", n=400)

    now = datetime(2026, 4, 24, tzinfo=UTC)
    snapshot = regime_refresh.run_refresh(data_dir=tmp_path, now=now)

    state_path = tmp_path / "regime" / "state.json"
    history_path = tmp_path / "regime" / "history.jsonl"
    assert state_path.exists()
    assert history_path.exists()

    on_disk = json.loads(state_path.read_text())
    # Expect at least the vol-percentile detector to have classified something
    assert "vol_regime" in on_disk
    assert "hurst" in on_disk
    assert snapshot["_updated_at"].endswith("Z")


def test_regime_refresh_no_prices(tmp_path: Path) -> None:
    """No reference price series → still writes a snapshot with None fields."""
    now = datetime(2026, 4, 24, tzinfo=UTC)
    snapshot = regime_refresh.run_refresh(data_dir=tmp_path, now=now)
    assert snapshot["hmm_regime"] is None
    assert (tmp_path / "regime" / "state.json").exists()


def test_try_hmm_reads_detector_output_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_try_hmm`` must read the keys ``HMMRegimeDetector.predict`` actually
    emits — ``hmm_regime``/``hmm_bull_prob``/``hmm_bear_prob`` — not the legacy
    ``regime``/``bull_prob``/``bear_prob``. Reading the wrong keys silently
    leaves the nightly snapshot's HMM fields ``None`` even with a fitted model.
    """
    import sibyl.learning.hmm_regime as hmm_mod
    from sibyl.learning.regime_state import RegimeState

    class _FakeDetector:
        @classmethod
        def load(cls, _path: object) -> _FakeDetector:
            return cls()

        def predict(self, _prices: object) -> dict[str, float]:
            # Canonical detector output: 0=bear (lowest mean return).
            return {"hmm_regime": 0.0, "hmm_bull_prob": 0.2, "hmm_bear_prob": 0.7}

    monkeypatch.setattr(hmm_mod, "HMMRegimeDetector", _FakeDetector)

    artifact = tmp_path / "regime" / "hmm_regime.json"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("{}")  # presence is all the guard checks

    state = RegimeState()
    regime_refresh._try_hmm(state, [1.0] * 64, tmp_path)

    assert state.hmm_regime == 0
    assert state.hmm_bull_prob == pytest.approx(0.2)
    assert state.hmm_bear_prob == pytest.approx(0.7)


def test_ensure_hmm_artifact_fits_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing in the repo produces data/regime/hmm_regime.json, so _try_hmm
    always skips and the HMM regime (+ the flywheel ingress) is dark. The
    producer must fit + save it when the artifact is absent."""
    import sibyl.learning.hmm_regime as hmm_mod

    saved: list[str] = []

    class _FakeDet:
        def __init__(self, *a, **k):
            pass

        def fit(self, prices):
            return self

        def save(self, path):
            Path(path).write_text("{}")
            saved.append(str(path))

    monkeypatch.setattr(hmm_mod, "HMMRegimeDetector", _FakeDet)
    regime_refresh._ensure_hmm_artifact([1.0] * 100, tmp_path)
    assert (tmp_path / "regime" / "hmm_regime.json").exists()
    assert saved


def test_ensure_hmm_artifact_skips_when_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sibyl.learning.hmm_regime as hmm_mod

    fits: list[int] = []

    class _FakeDet:
        def __init__(self, *a, **k):
            pass

        def fit(self, prices):
            fits.append(1)
            return self

        def save(self, path):
            pass

    monkeypatch.setattr(hmm_mod, "HMMRegimeDetector", _FakeDet)
    artifact = tmp_path / "regime" / "hmm_regime.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("{}")  # just created → fresh
    regime_refresh._ensure_hmm_artifact([1.0] * 100, tmp_path)
    assert fits == []  # fresh artifact is not refit


def test_ensure_hmm_artifact_refits_when_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import time

    import sibyl.learning.hmm_regime as hmm_mod

    fits: list[int] = []

    class _FakeDet:
        def __init__(self, *a, **k):
            pass

        def fit(self, prices):
            fits.append(1)
            return self

        def save(self, path):
            Path(path).write_text("{}")

    monkeypatch.setattr(hmm_mod, "HMMRegimeDetector", _FakeDet)
    artifact = tmp_path / "regime" / "hmm_regime.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("{}")
    old = time.time() - 30 * 86400  # 30 days old
    os.utime(artifact, (old, old))
    regime_refresh._ensure_hmm_artifact([1.0] * 100, tmp_path)
    assert fits == [1]  # stale → refit


def test_publish_transitions_emits_hmm_and_vol() -> None:
    """``_publish_transitions`` maps a RegimeState into RegimeTransitionPublisher
    .observe() calls — the regime->flywheel ingress that was never wired. HMM
    confidence is the posterior prob of the asserted state (0=bear, 2=bull);
    vol confidence is 2*|percentile-0.5| (suppresses near-boundary flapping)."""
    from sibyl.learning.regime_state import RegimeState

    calls: list[tuple] = []

    class _RecordingPublisher:
        def observe(self, *, domain: str, dimension: str, new_state: str, confidence: float):
            calls.append((domain, dimension, new_state, round(float(confidence), 3)))
            return None

    state = RegimeState(
        hmm_regime=0,  # bear
        hmm_bull_prob=0.1,
        hmm_bear_prob=0.8,
        vol_regime=2,  # high
        vol_percentile=0.9,
    )
    regime_refresh._publish_transitions(state, "crypto", publisher=_RecordingPublisher())

    assert ("crypto", "hmm", "bear", 0.8) in calls  # bear -> hmm_bear_prob
    assert ("crypto", "vol", "high", 0.8) in calls  # 2*|0.9-0.5| = 0.8


def test_ensure_anomaly_subscriber_attaches_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """regime_refresh runs as a STANDALONE service that never goes through the
    LiveTrader factory, so the publisher's get_subscriber() is None and every
    regime_change silently no-ops (verified 2026-06-10). run_refresh must attach
    a subscriber itself — otherwise the whole ingress is a dead end."""
    import sibyl.learning.anomaly_to_ticket as att
    import sibyl.research.queue as rq

    att.set_subscriber(None)
    monkeypatch.setattr(rq, "ResearchQueue", lambda *a, **k: object())
    sentinel = object()
    monkeypatch.setattr(att, "AnomalyToTicketSubscriber", lambda *a, **k: sentinel)
    try:
        regime_refresh._ensure_anomaly_subscriber()
        assert att.get_subscriber() is sentinel
    finally:
        att.set_subscriber(None)


def test_ensure_anomaly_subscriber_keeps_existing() -> None:
    """An already-attached subscriber (e.g. shared process) is not clobbered."""
    import sibyl.learning.anomaly_to_ticket as att

    existing = object()
    att.set_subscriber(existing)
    try:
        regime_refresh._ensure_anomaly_subscriber()
        assert att.get_subscriber() is existing
    finally:
        att.set_subscriber(None)


def test_publish_transitions_no_domain_is_noop() -> None:
    """Empty domain → nothing published (the router would drop it anyway)."""
    from sibyl.learning.regime_state import RegimeState

    calls: list[tuple] = []

    class _RecordingPublisher:
        def observe(self, **kwargs):
            calls.append(kwargs)

    regime_refresh._publish_transitions(
        RegimeState(hmm_regime=2, hmm_bull_prob=0.9, hmm_bear_prob=0.05),
        "",
        publisher=_RecordingPublisher(),
    )
    assert calls == []
