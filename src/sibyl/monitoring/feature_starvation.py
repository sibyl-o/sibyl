"""Observe-only feature-starvation tripwire.

When a domain's feature pipeline is starved at score time (no DB handle, empty
prediction context, all-NaN features), the model silently returns the neutral
``{"probability": 0.5, "confidence": 0.0}`` stub — a fully dark book with no
error. This module makes that LOUDLY OBSERVABLE without ever blocking a trade.

Design (audit item C, observe-first):
- Detection is on the prediction OUTPUT SHAPE, not the feature vector — every
  domain funnels through ``model.predict_full()`` and the starved stub is
  universal: ``prob≈0.5 ∧ conf≈0 ∧ no rich payload``. So detection needs zero
  per-model plumbing and zero risk-path changes.
- The observer is wired strictly between the prediction result and the
  ``CachedPrediction`` build in ``DirectionalStrategy._get_prediction`` (and the
  ``HybridStrategy`` mirror): it reads, never mutates, and is wrapped fail-soft,
  so the trade path is bit-for-bit unchanged. It is NOT wired into the
  RiskManager — ``enforce_feature_health`` stays off; this is purely a tripwire.
- Enrichment: when a result carries a flat ``_features`` dict (crypto/economics
  stamp it), the failed critical feature group is named via the existing
  ``FeatureHealthChecker`` in observe config (block_on_*=False). Best-effort.

This is a regression tripwire for the just-fixed starvation root causes (NFL db
auto-init #1054, MLB/NHL season default #1055, economics macro #1056) plus
weather/future starvation. The in-process counter is surfaced read-only at
``/api/portal/feature-starvation``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Starvation sentinel thresholds.
_PROB_EPS = 0.02  # |prob - 0.5| below this == neutral
_CONF_EPS = 1e-6  # confidence at/below this == zero (healthy models floor > 0)

# Re-warn cooldown per (domain, signature) so the per-contract-per-cycle hot
# loop can't flood journald. The counter still bumps on every observation.
_WARN_COOLDOWN_S = 900.0
_BUCKET_MAXLEN = 512

# Keys a bare stub result may legitimately carry. Any key BEYOND these marks a
# "rich" result that must NOT be flagged (a genuine ~50/50 real prediction).
_STUB_KEYS = frozenset(
    {
        "probability",
        "confidence",
        "model_type",
        "reason",
        "error",
        "should_trade",
        "_features",
        "domain",
        # Universal conformal-interval + drift payload that EVERY XGBoost-domain
        # result carries (Venn-ABERS bounds + drift de-lever scale) — present on a
        # bare stub too, so they are NOT a "rich signal". Without these, the sports
        # honest stub ({prob:0.5, conf:0, prob_lower, prob_upper, drift_scale}) read
        # as rich and escaped the tripwire (the MLB/NHL gap behind #1095/#1101).
        # Safe because the conf<=_CONF_EPS gate already excludes real predictions
        # (those floor confidence > 0); only the no-data stub reaches here.
        "prob_lower",
        "prob_upper",
        "drift_scale",
    }
)

# model_type suffixes that explicitly mark a non-feature / fallback stub.
_STUB_MODEL_TYPE_SUFFIXES = (
    "baseline",
    "band_bs",
    "no_prediction",
    "no_forecast_data",
    "neutral",
    "stub",
)


@dataclass(frozen=True)
class StarvationVerdict:
    """A classified feature-starvation observation (no domain — observe() adds it)."""

    reason: str
    prob: float
    conf: float
    features: dict[str, float] | None = None


def _features_degraded(feats: dict[str, float], *, max_missing_ratio: float = 0.8) -> bool:
    """True iff the feature dict is mostly missing (NaN/None) — the starvation
    signature. An empty dict is degraded. A 0.0 value counts as PRESENT (a
    legitimately-zero feature is not starvation)."""
    if not feats:
        return True
    total = len(feats)
    missing = sum(1 for v in feats.values() if v is None or (isinstance(v, float) and v != v))
    return (missing / total) >= max_missing_ratio


def classify_prediction(result: object, prob: float, conf: float) -> StarvationVerdict | None:
    """Return a verdict iff ``result`` looks like the starved neutral stub.

    Two detection paths:
      1. ALL-NaN features: a result carrying a non-empty feature dict whose
         values are ALL missing (NaN/None) is starved regardless of prob/conf —
         catches models (economics) whose in-model recalibration moves the
         starved neutral base away from 0.5 before the result is observable.
         Explicit ``should_trade=False`` results are exempt (loud decline).
      2. Neutral-stub shape: ``|prob - 0.5| < _PROB_EPS`` AND ``conf <= _CONF_EPS``
    (a starved model returns the neutral stub). Because a genuine 50/50 call has
    the SAME shape (confidence = |p-0.5|*2 == 0 at p=0.5), we disambiguate:
      - if the result carries a feature dict, flag only when those features are
        DEGRADED (mostly NaN) — a coin-flip on real features is not starvation;
      - if there is no feature dict, flag only a bare/marked stub (only stub
        keys, or should_trade=False / error / a stub model_type), never a rich
        result.
    Pure + total: never raises.
    """
    try:
        if not isinstance(result, dict):
            return None
        model_type = str(result.get("model_type", ""))
        feats = result.get("_features")
        if not isinstance(feats, dict):
            feats = result.get("features")
        features = feats if isinstance(feats, dict) else None

        # An ALL-NaN non-empty feature dict is unambiguous starvation regardless
        # of the neutral-stub prob/conf gates: no model produces a real prediction
        # from a feature vector with zero information. The gates alone are blind
        # to economics — its in-model recalibration (calibration_tracker /
        # LaSCal) moves the starved 0.5 base to the EMA market prior (~0.36
        # observed) with nonzero heuristic confidence, so the stub shape never
        # fires while FRED is starved. An explicit should_trade=False result is
        # exempt (a loud decline — e.g. crypto expired/intrinsic — not a book
        # going silently dark; the quality gate already blocks it).
        if (
            features
            and all(not _is_present(v) for v in features.values())
            and result.get("should_trade") is not False
        ):
            return StarvationVerdict(
                reason=model_type or "all_nan_features",
                prob=prob,
                conf=conf,
                features=features,
            )

        # Positive-form guards so a NaN prob/conf returns None (NaN comparisons
        # are all False — `abs(nan-0.5) >= eps` would NOT trip the negative form).
        if not (abs(prob - 0.5) < _PROB_EPS):
            return None
        if not (conf <= _CONF_EPS):
            return None  # healthy models floor confidence above zero

        if features is not None:
            if not _features_degraded(features):
                return None  # 50/50 on real features == genuine coin-flip
            return StarvationVerdict(
                reason=model_type or "degraded_features",
                prob=prob,
                conf=conf,
                features=features,
            )

        # No feature dict — flag only a bare/marked stub, not a rich result.
        rich_keys = set(result.keys()) - _STUB_KEYS
        is_stub = (
            not rich_keys
            or result.get("should_trade") is False
            or bool(result.get("error"))
            or any(model_type.endswith(s) for s in _STUB_MODEL_TYPE_SUFFIXES)
        )
        if not is_stub:
            return None
        return StarvationVerdict(
            reason=model_type or "neutral_stub", prob=prob, conf=conf, features=None
        )
    except Exception:  # noqa: BLE001 — classifier must never break the score path
        return None


def _is_present(v: object) -> bool:
    """A feature value is PRESENT iff it is not None and not NaN. 0.0 is present
    (a legitimately-zero feature is not starvation)."""
    return v is not None and not (isinstance(v, float) and v != v)


def _missing_critical_groups(
    features: dict[str, float] | None, feature_groups: dict[str, dict] | None
) -> list[str]:
    """Best-effort: name the critical feature groups that are absent/NaN-starved.

    NOTE: deliberately NOT FeatureHealthChecker — that counts NaN as "nonzero"
    (it was built to catch ZERO-compression, not NaN starvation). Starvation
    NaN-fills, so we count present (non-NaN, non-None) values per critical group.
    Returns [] when no feature dict / groups. Best-effort: never raises.
    """
    if not features or not feature_groups:
        return []
    try:
        missing: list[str] = []
        for name, gdef in feature_groups.items():
            if not gdef.get("critical"):
                continue
            prefixes = gdef.get("prefixes", [])
            group_vals = [v for k, v in features.items() if any(k.startswith(p) for p in prefixes)]
            present = sum(1 for v in group_vals if _is_present(v))
            if present < int(gdef.get("min_count", 1)):
                missing.append(name)
        return missing
    except Exception:  # noqa: BLE001 — enrichment is best-effort only
        return []


class FeatureStarvationCounter:
    """Process-local feature-starvation tracker per (domain, signature).

    Thread-safe via a single lock. Resets on process restart (intentional —
    matches HandlerErrorCounter). Observe-only: it logs and counts, never blocks.
    """

    def __init__(self, *, bucket_maxlen: int = _BUCKET_MAXLEN) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=bucket_maxlen))
        self._last_warn: dict[str, float] = {}
        # #1078 shadow metric: how many signals the RiskManager feature-starvation
        # gate WOULD have blocked per domain (recorded whether or not enforcement is
        # on). The operator watches this to size the false-positive rate before
        # flipping enforce_feature_starvation True.
        self._would_block: dict[str, int] = defaultdict(int)
        self._would_block_last_log: dict[str, float] = {}
        self._lock = threading.Lock()

    def observe(
        self,
        domain: str | None,
        contract_id: str,
        verdict: StarvationVerdict,
        *,
        feature_groups: dict[str, dict] | None = None,
    ) -> None:
        """Record one starvation observation; emit at most one warning per
        (domain, signature) within the cooldown window. Fully fail-soft."""
        try:
            dom = domain or "unknown"
            missing = _missing_critical_groups(verdict.features, feature_groups)
            signature = f"{dom}|{verdict.reason}|{','.join(sorted(missing))}"
            now = time.time()

            should_warn = False
            with self._lock:
                self._buckets[dom].append(now)
                last = self._last_warn.get(signature, 0.0)
                if now - last >= _WARN_COOLDOWN_S:
                    self._last_warn[signature] = now
                    should_warn = True

            if should_warn:
                logger.warning(
                    "feature_starvation: domain=%s scoring the neutral stub "
                    "(prob=%.3f conf=%.3f reason=%s missing_critical_groups=%s) — "
                    "feature pipeline appears starved; book is dark for this domain. "
                    "example_contract=%s",
                    dom,
                    verdict.prob,
                    verdict.conf,
                    verdict.reason,
                    missing or "n/a",
                    contract_id,
                )
        except Exception:  # noqa: BLE001 — observe must never raise into the score path
            logger.debug("feature_starvation observe failed", exc_info=True)

    def is_starved_recently(
        self, domain: str, *, window_s: float = 300.0, threshold: int = 5
    ) -> bool:
        """Return True if this domain has logged `threshold` starvation events in the window.
        This is the read-path for the fail-closed RiskManager gate.
        """
        return self.count_in_window(domain, window_s=window_s) >= threshold

    def count_in_window(self, domain: str, *, window_s: float = 3600.0) -> int:
        cutoff = time.time() - window_s
        with self._lock:
            bucket = self._buckets.get(domain)
            if not bucket:
                return 0
            return sum(1 for ts in bucket if ts >= cutoff)

    def record_would_block(self, domain: str | None) -> int:
        """Record that the RiskManager feature-starvation gate would block a signal.

        Called on every starved signal — whether or not ``enforce_feature_starvation``
        is active — so the operator can measure the would-have-blocked rate during the
        observe soak before enabling enforcement. Returns the running per-domain count.
        Fully fail-soft (a shadow metric must never raise into the signal path).
        """
        dom = domain or "unknown"
        n = 0
        should_log = False
        try:
            now = time.time()
            with self._lock:
                self._would_block[dom] += 1
                n = self._would_block[dom]
                if now - self._would_block_last_log.get(dom, 0.0) >= _WARN_COOLDOWN_S:
                    self._would_block_last_log[dom] = now
                    should_log = True
            if should_log:
                logger.warning(
                    "feature_starvation: domain=%s would-have-blocked %d signal(s) at the "
                    "RiskManager gate — measure this before enabling enforce_feature_starvation.",
                    dom,
                    n,
                )
        except Exception:  # noqa: BLE001 — shadow metric must never raise into the signal path
            logger.debug("feature_starvation record_would_block failed", exc_info=True)
        return n

    def would_block_count(self, domain: str) -> int:
        with self._lock:
            return self._would_block.get(domain, 0)

    def snapshot(
        self,
        *,
        domains: Iterable[str] | None = None,
        windows: tuple[tuple[str, float], ...] = (
            ("stub_5m", 300.0),
            ("stub_1h", 3600.0),
        ),
    ) -> list[dict[str, object]]:
        """Per-domain rolling-window stub counts + a colour bucket, for the
        ops dashboard. Stable shape; display-only."""
        if domains is None:
            with self._lock:
                domains = sorted(self._buckets.keys())
        out: list[dict[str, object]] = []
        for dom in domains:
            row: dict[str, object] = {"domain": dom}
            count_1h = 0
            for label, window_s in windows:
                c = self.count_in_window(dom, window_s=window_s)
                row[label] = c
                if label == "stub_1h":
                    count_1h = c
            row["would_block"] = self.would_block_count(dom)
            row["color"] = _color_for(count_1h)
            out.append(row)
        return out


def _color_for(stub_1h: int) -> str:
    """Map a 1-hour stub count to an operator colour. A starved domain scores
    the stub every contract every cycle, so any sustained count is concerning."""
    if stub_1h >= 20:
        return "red"
    if stub_1h >= 1:
        return "yellow"
    return "green"


_singleton: FeatureStarvationCounter | None = None
_singleton_lock = threading.Lock()


def get_counter() -> FeatureStarvationCounter:
    """Return the process-wide feature-starvation counter, lazily constructed."""
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                _singleton = FeatureStarvationCounter()
    return _singleton
