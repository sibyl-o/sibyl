"""Regime state nightly refresh.

Loads the most recent price / macro / credit series we can find, runs
every regime detector whose public API we understand, and persists a
``RegimeState`` snapshot to:

  - ``data/regime/state.json`` — latest snapshot (overwrite)
  - ``data/regime/history.jsonl`` — append historical trail

Detectors invoked (all are skipped if the required input is missing):

  * ``VolPercentileRegime.classify(prices)``           → vol_regime, vol_percentile
  * ``HurstRegimeDetector.classify(prices)``           → hurst, hurst_regime
  * ``HMMRegimeDetector`` — a lazy producer (``_ensure_hmm_artifact``) fits +
    saves ``data/regime/hmm_regime.json`` for the reference series when it is
    missing or stale (>7d), then ``.predict(prices)`` runs against it. An HMM
    fit on a few hundred daily points is sub-second, so the refit is ~weekly;
    without this nothing produced the artifact and the HMM regime stayed dark.
  * ``CorrelationRegimeDetector`` — same deal, load-if-available.
  * ``MacroRegimeDetector`` — same.
  * ``CreditRegimeDetector.classify(...)`` if credit series available.

Usage::

    uv run python scripts/regime_refresh.py run

Exit codes:
    0 — success (partial results ok)
    1 — unexpected error
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

logger = logging.getLogger(__name__)

app = typer.Typer(help="Regime state nightly refresh", no_args_is_help=True)


@app.callback()
def _root() -> None:
    """Regime state nightly refresh — see module docstring."""


def _data_dir() -> Path:
    return Path(os.environ.get("SIBYL_DATA_DIR", "data"))


def _load_reference_prices(data_dir: Path) -> tuple[Any, str]:
    """Find a recent price series to feed price-based detectors.

    Tries in order:
      - ``data/crypto/BTC_1d.parquet`` (or any BTC parquet)
      - ``data/equities/SPY_1d.parquet``
    Returns ``(prices, domain)`` where ``prices`` is a numpy 1D array of close
    prices (or None) and ``domain`` is the source domain the series came from
    ("crypto"/"equities", "" if none) — used to attribute regime-transition
    events to a domain for the flywheel.
    """
    try:
        import numpy as np
    except ImportError:
        logger.warning("numpy missing; cannot run price-based regime detectors")
        return None, ""

    candidates = [
        data_dir / "crypto" / "BTC_1d.parquet",
        data_dir / "crypto" / "BTCUSDT_1d.parquet",
        data_dir / "equities" / "SPY_1d.parquet",
    ]
    crypto_dir = data_dir / "crypto"
    if crypto_dir.exists():
        candidates.extend(sorted(crypto_dir.glob("*1d*.parquet")))
    for path in candidates:
        if not path.exists():
            continue
        try:
            import pyarrow.parquet as pq

            table = pq.read_table(path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("parquet read failed %s: %s", path, exc)
            continue
        for col in ("close", "Close", "c", "price"):
            if col in table.column_names:
                domain = "equities" if "equities" in path.parts else "crypto"
                return np.asarray(table[col].to_pylist(), dtype=float), domain
    return None, ""


def _ensure_anomaly_subscriber() -> None:
    """Attach an ``AnomalyToTicketSubscriber`` if this process has none.

    ``regime_refresh`` runs as a standalone oneshot service that does NOT go
    through the LiveTrader factory (``cli/factory.py``), so without this the
    publisher's ``get_subscriber()`` is ``None`` and every ``regime_change``
    silently no-ops — the ingress dead-ends before ``research_queue`` (verified
    2026-06-10). Mirrors the factory's attach. Fail-soft: a missing DB just
    leaves the subscriber unattached (publish degrades to a no-op, as before).
    """
    try:
        from sibyl.learning.anomaly_to_ticket import (
            AnomalyToTicketSubscriber,
            get_subscriber,
            set_subscriber,
        )

        if get_subscriber() is None:
            from sibyl.research.queue import ResearchQueue

            set_subscriber(AnomalyToTicketSubscriber(queue=ResearchQueue()))
    except Exception:  # noqa: BLE001
        logger.debug("anomaly subscriber attach skipped", exc_info=True)


def _safe_observe(
    publisher: Any, domain: str, dimension: str, new_state: str, confidence: float
) -> None:
    """Fail-soft call into RegimeTransitionPublisher.observe."""
    try:
        publisher.observe(
            domain=domain,
            dimension=dimension,
            new_state=new_state,
            confidence=float(confidence),
        )
    except Exception:  # noqa: BLE001
        logger.debug("regime observe failed (%s/%s)", domain, dimension, exc_info=True)


def _publish_transitions(state: Any, domain: str, *, publisher: Any = None) -> None:
    """Emit regime-transition observations into the flywheel ingress.

    Maps the freshly-computed ``RegimeState`` onto
    ``RegimeTransitionPublisher.observe`` calls (the ingress that closes
    regime-change → anomaly_router → research_queue, ADR-005). The publisher
    tracks prior state, applies the confidence gate (0.7) and daily dedup, so
    this only needs to map state → (dimension, label, confidence). It is
    intentionally fail-soft and off any trading hot path.

    HMM confidence = posterior probability of the *asserted* state
    (0=bear→hmm_bear_prob, 2=bull→hmm_bull_prob, 1=neutral→1-bull-bear).
    Vol confidence = ``2*|percentile-0.5|`` so near-boundary buckets (which the
    detector flips on with low conviction) stay below the publisher's gate.
    """
    if not domain:
        return  # router would drop a domain-less regime_change
    if publisher is None:
        try:
            from sibyl.learning.regime_transition_publisher import get_publisher

            publisher = get_publisher()
        except Exception:  # noqa: BLE001
            return

    # HMM dimension (0=bear, 1=neutral, 2=bull)
    if state.hmm_regime is not None:
        reg = int(state.hmm_regime)
        new_state = {0: "bear", 1: "neutral", 2: "bull"}.get(reg)
        bull, bear = state.hmm_bull_prob, state.hmm_bear_prob
        conf: float | None = None
        if reg == 2 and bull is not None:
            conf = float(bull)
        elif reg == 0 and bear is not None:
            conf = float(bear)
        elif reg == 1 and bull is not None and bear is not None:
            conf = max(0.0, 1.0 - float(bull) - float(bear))
        if new_state is not None and conf is not None and conf == conf:  # not NaN
            _safe_observe(publisher, domain, "hmm", new_state, conf)

    # Vol dimension (0=low, 1=medium, 2=high)
    if state.vol_regime is not None and state.vol_percentile is not None:
        new_state = {0: "low", 1: "medium", 2: "high"}.get(int(state.vol_regime))
        pct = float(state.vol_percentile)
        if new_state is not None and pct == pct:  # not NaN
            _safe_observe(publisher, domain, "vol", new_state, min(1.0, 2.0 * abs(pct - 0.5)))


def _try_vol_regime(state: Any, prices: Any) -> None:
    try:
        from sibyl.learning.vol_regime import VolPercentileRegime
    except ImportError as exc:
        logger.info("skipping vol regime: %s", exc)
        return
    det = VolPercentileRegime()
    result = det.classify(prices)
    reg = result.get("vol_regime")
    pct = result.get("vol_percentile")
    if reg is not None and reg == reg:  # not NaN
        state.vol_regime = int(reg)
    if pct is not None and pct == pct:
        state.vol_percentile = float(pct)


def _try_hurst(state: Any, prices: Any) -> None:
    try:
        from sibyl.learning.hurst_regime import HurstRegimeDetector
    except ImportError as exc:
        logger.info("skipping hurst: %s", exc)
        return
    det = HurstRegimeDetector()
    result = det.classify(prices)
    h = result.get("hurst")
    reg = result.get("hurst_regime")
    if h is not None and h == h:
        state.hurst = float(h)
    if reg is not None and reg == reg:
        state.hurst_regime = int(reg)


def _ensure_hmm_artifact(
    prices: Any,
    data_dir: Path,
    *,
    max_age_days: int = 7,
    now: datetime | None = None,
) -> None:
    """Fit + save ``data/regime/hmm_regime.json`` for the reference series if it
    is missing or stale.

    The nightly ``_try_hmm`` only PREDICTS from this artifact, so without a
    producer the HMM regime — and the regime→flywheel ingress — stays dark
    (verified 2026-06-10: nothing in the repo writes this file; the crypto
    trainer saves only to its model dir). An HMM fit on a few hundred daily
    points is sub-second, so a lazy refit (only when missing or older than
    ``max_age_days``) keeps the nightly job fast while keeping the artifact
    fresh. Fail-soft: any error leaves the existing artifact untouched.
    """
    try:
        from sibyl.learning.hmm_regime import HMMRegimeDetector
    except ImportError as exc:
        logger.info("skipping HMM artifact fit: %s", exc)
        return
    artifact = data_dir / "regime" / "hmm_regime.json"
    if artifact.exists():
        age = (now or datetime.now(UTC)) - datetime.fromtimestamp(artifact.stat().st_mtime, UTC)
        if age.days < max_age_days:
            return  # fresh enough — predict from it, don't refit
    if prices is None or len(prices) < 60:
        return  # HMMRegimeDetector.fit needs >= 60 observations
    try:
        artifact.parent.mkdir(parents=True, exist_ok=True)
        HMMRegimeDetector(n_states=3).fit(prices).save(artifact)
        logger.info("fit + saved reference HMM artifact: %s", artifact)
    except Exception:  # noqa: BLE001 — never wedge the nightly on a fit failure
        logger.warning("HMM artifact refit failed; leaving as-is", exc_info=True)


def _try_hmm(state: Any, prices: Any, data_dir: Path) -> None:
    try:
        from sibyl.learning.hmm_regime import HMMRegimeDetector
    except ImportError as exc:
        logger.info("skipping hmm: %s", exc)
        return
    artifact = data_dir / "regime" / "hmm_regime.json"
    if not artifact.exists():
        logger.info("no HMM artifact at %s; skipping HMM predict", artifact)
        return
    try:
        det = HMMRegimeDetector.load(artifact)
        result = det.predict(prices)
    except Exception as exc:  # noqa: BLE001
        logger.warning("HMM predict failed: %s", exc)
        return
    # HMMRegimeDetector.predict emits hmm_regime/hmm_bull_prob/hmm_bear_prob
    # (hmm_regime.py:166-169). Reading the legacy regime/bull_prob/bear_prob
    # keys silently left these snapshot fields None even with a fitted model.
    reg = result.get("hmm_regime")
    if reg is not None and reg == reg:
        state.hmm_regime = int(reg)
    bp = result.get("hmm_bull_prob")
    if bp is not None and bp == bp:
        state.hmm_bull_prob = float(bp)
    br = result.get("hmm_bear_prob")
    if br is not None and br == br:
        state.hmm_bear_prob = float(br)


def _persist(state: Any, data_dir: Path, now: datetime) -> dict[str, Any]:
    out_dir = data_dir / "regime"
    out_dir.mkdir(parents=True, exist_ok=True)
    snapshot = asdict(state)
    snapshot["_updated_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    (out_dir / "state.json").write_text(json.dumps(snapshot, indent=2))

    history_path = out_dir / "history.jsonl"
    with history_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(snapshot) + "\n")
    return snapshot


def run_refresh(
    *,
    data_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run every regime detector and persist the resulting RegimeState."""
    from sibyl.learning.regime_state import RegimeState

    data_dir = data_dir or _data_dir()
    now = now or datetime.now(UTC)

    state = RegimeState()
    prices, ref_domain = _load_reference_prices(data_dir)
    if prices is not None and len(prices) >= 32:
        _try_vol_regime(state, prices)
        _try_hurst(state, prices)
        _ensure_hmm_artifact(prices, data_dir)  # produce the artifact _try_hmm reads
        _try_hmm(state, prices, data_dir)
        # Close the regime → flywheel ingress (ADR-005). The standalone service
        # must attach its own anomaly subscriber (the publisher otherwise
        # no-ops). Use a data_dir-scoped publisher so prior-state persistence
        # stays beside the snapshot (and tests don't write the repo data/ dir).
        try:
            _ensure_anomaly_subscriber()
            from sibyl.learning.regime_transition_publisher import (
                RegimeTransitionPublisher,
            )

            pub = RegimeTransitionPublisher(
                state_path=str(data_dir / "regime_transition_state.json")
            )
            _publish_transitions(state, ref_domain, publisher=pub)
        except Exception:  # noqa: BLE001
            logger.debug("regime transition publish skipped", exc_info=True)
    else:
        logger.info("no reference price series; price-based regimes skipped")

    snapshot = _persist(state, data_dir, now)
    logger.info("regime refresh wrote snapshot with keys=%s", list(snapshot.keys()))
    return snapshot


@app.command("run")
def run() -> None:
    """Execute the nightly regime refresh."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        run_refresh()
    except Exception:
        logger.exception("regime_refresh failed")
        sys.exit(1)


if __name__ == "__main__":
    app()
