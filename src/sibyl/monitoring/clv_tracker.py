"""Closing Line Value (CLV) tracker for bet quality assessment.

CLV is the gold standard metric for sports betting model skill: it measures
whether the closing line moved in the direction of your bet.

CLV = closing_prob - entry_prob  (YES bets)
CLV = entry_prob - closing_prob  (NO bets)

Positive CLV → you bought at a better price than the market's final consensus.

Reference: closing-line-value-as-skill-signal [sports, P2].
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CLVConfig:
    min_bets_for_significance: int = 30
    positive_clv_threshold: float = 0.0
    alert_on_negative_clv: bool = True
    negative_clv_window: int = 50
    negative_clv_threshold: float = -0.02
    n_bins: int = 10
    elite_clv_cents: float = 3.0
    good_clv_cents: float = 1.0
    marginal_clv_cents: float = 0.0


@dataclass
class CLVRecord:
    contract_id: str
    domain: str
    side: str
    entry_price_cents: int
    closing_price_cents: int
    model_prob: float
    clv_cents: float
    clv_pct: float
    timestamp: str = ""
    outcome: int | None = None


@dataclass
class CLVSummary:
    n_bets: int
    mean_clv_cents: float
    median_clv_cents: float
    std_clv_cents: float
    positive_clv_rate: float
    mean_clv_pct: float
    skill_tier: str
    t_statistic: float
    p_value: float
    is_significant: bool
    per_domain: dict[str, dict[str, float]] = field(default_factory=dict)
    roi_vs_clv_correlation: float = 0.0


class CLVTracker:
    def __init__(self, config: CLVConfig | None = None) -> None:
        self._config = config or CLVConfig()
        self._records: list[CLVRecord] = []

    @property
    def config(self) -> CLVConfig:
        return self._config

    @property
    def n_bets(self) -> int:
        return len(self._records)

    def record_bet(
        self,
        contract_id: str,
        domain: str,
        side: str,
        entry_price_cents: int,
        closing_price_cents: int,
        model_prob: float,
        *,
        timestamp: str = "",
        outcome: int | None = None,
    ) -> CLVRecord:
        if side.lower() == "yes":
            clv_cents = float(closing_price_cents - entry_price_cents)
        else:
            clv_cents = float(entry_price_cents - closing_price_cents)

        clv_pct = clv_cents / entry_price_cents if entry_price_cents > 0 else 0.0

        record = CLVRecord(
            contract_id=contract_id,
            domain=domain,
            side=side.lower(),
            entry_price_cents=entry_price_cents,
            closing_price_cents=closing_price_cents,
            model_prob=model_prob,
            clv_cents=clv_cents,
            clv_pct=clv_pct,
            timestamp=timestamp,
            outcome=outcome,
        )
        self._records.append(record)
        return record

    def summarize(self, *, domain: str | None = None, last_n: int | None = None) -> CLVSummary:
        records = self._filter_records(domain=domain, last_n=last_n)
        cfg = self._config

        if not records:
            return CLVSummary(
                n_bets=0,
                mean_clv_cents=0.0,
                median_clv_cents=0.0,
                std_clv_cents=0.0,
                positive_clv_rate=0.0,
                mean_clv_pct=0.0,
                skill_tier="negative",
                t_statistic=0.0,
                p_value=1.0,
                is_significant=False,
            )

        clvs = np.array([r.clv_cents for r in records])
        clv_pcts = np.array([r.clv_pct for r in records])
        n = len(clvs)

        mean_clv = float(np.mean(clvs))
        median_clv = float(np.median(clvs))
        std_clv = float(np.std(clvs, ddof=1)) if n > 1 else 0.0
        positive_rate = float(np.mean(clvs > 0))
        mean_pct = float(np.mean(clv_pcts))

        if std_clv > 0 and n > 1:
            t_stat = mean_clv / (std_clv / math.sqrt(n))
            p_val = 2.0 * (1.0 - _normal_cdf(abs(t_stat)))
        else:
            t_stat = 0.0
            p_val = 1.0

        is_sig = p_val < 0.05 and n >= cfg.min_bets_for_significance
        skill_tier = self._classify_skill(mean_clv)
        per_domain = self._per_domain_stats(records)
        roi_corr = self._roi_clv_correlation(records)

        return CLVSummary(
            n_bets=n,
            mean_clv_cents=round(mean_clv, 4),
            median_clv_cents=round(median_clv, 4),
            std_clv_cents=round(std_clv, 4),
            positive_clv_rate=round(positive_rate, 4),
            mean_clv_pct=round(mean_pct, 6),
            skill_tier=skill_tier,
            t_statistic=round(t_stat, 4),
            p_value=round(p_val, 6),
            is_significant=is_sig,
            per_domain=per_domain,
            roi_vs_clv_correlation=round(roi_corr, 4),
        )

    def check_degradation(self) -> dict[str, Any]:
        cfg = self._config
        if not cfg.alert_on_negative_clv:
            return {"degraded": False, "recent_clv": 0.0, "threshold": cfg.negative_clv_threshold}
        recent = self._filter_records(last_n=cfg.negative_clv_window)
        if len(recent) < cfg.min_bets_for_significance:
            return {"degraded": False, "recent_clv": 0.0, "threshold": cfg.negative_clv_threshold}
        avg_clv = float(np.mean([r.clv_cents for r in recent]))
        return {
            "degraded": avg_clv < cfg.negative_clv_threshold,
            "recent_clv": round(avg_clv, 4),
            "threshold": cfg.negative_clv_threshold,
        }

    def get_records(
        self,
        *,
        domain: str | None = None,
        last_n: int | None = None,
    ) -> list[CLVRecord]:
        return self._filter_records(domain=domain, last_n=last_n)

    def _filter_records(
        self,
        *,
        domain: str | None = None,
        last_n: int | None = None,
    ) -> list[CLVRecord]:
        records = self._records
        if domain is not None:
            records = [r for r in records if r.domain == domain]
        if last_n is not None:
            records = records[-last_n:]
        return records

    def _classify_skill(self, mean_clv_cents: float) -> str:
        cfg = self._config
        if mean_clv_cents >= cfg.elite_clv_cents:
            return "elite"
        if mean_clv_cents >= cfg.good_clv_cents:
            return "good"
        if mean_clv_cents >= cfg.marginal_clv_cents:
            return "marginal"
        return "negative"

    def _per_domain_stats(self, records: list[CLVRecord]) -> dict[str, dict[str, float]]:
        by_domain: dict[str, list[float]] = defaultdict(list)
        for r in records:
            by_domain[r.domain].append(r.clv_cents)
        result: dict[str, dict[str, float]] = {}
        for domain, clvs in sorted(by_domain.items()):
            arr = np.array(clvs)
            result[domain] = {
                "n_bets": float(len(arr)),
                "mean_clv_cents": round(float(np.mean(arr)), 4),
                "positive_rate": round(float(np.mean(arr > 0)), 4),
            }
        return result

    def _roi_clv_correlation(self, records: list[CLVRecord]) -> float:
        settled = [r for r in records if r.outcome is not None]
        if len(settled) < 5:
            return 0.0
        clvs = np.array([r.clv_cents for r in settled])
        outcomes = np.array([float(r.outcome) for r in settled if r.outcome is not None])
        std_c, std_o = float(np.std(clvs)), float(np.std(outcomes))
        if std_c == 0 or std_o == 0:
            return 0.0
        return float(np.corrcoef(clvs, outcomes)[0, 1])


def _normal_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2))
