"""Read-only accessors for OCaml-written Festina IPC artifacts.

The OCaml CLI [festina-write] (ocaml/bin/main.ml) writes
``${IPC_BASE_DIR:-/tmp/sibyl-dx}/{vol_term,vrp,stress_headroom,es_stress_headroom}.json``
on its daily cadence. The equity-side three are consumed by the scoring
adapter (``score_ocaml_festina_cli.py``); ES stress is brand new (FU2
PR-3, #387) and feeds the dashboard soak comparison + a future
PortfolioOrchestrator consumer.

Pure-function readers — instantiating ``DXBridge`` here would trigger
its init-time chmod + cleanup_stale side effects, which we don't want
in a dashboard request path.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StressHeadroomEntry:
    """One Festina stress-headroom artifact (equity OR ES).

    ``source`` distinguishes the two — see Festina_writer in OCaml:
    - ``"stress_headroom"`` for the equity Bates-vs-proxy artifact
    - ``"es_stress_headroom"`` for the ES futures variant
    """

    as_of: str
    source: str
    scores: dict[str, float] = field(default_factory=dict)
    file_mtime: float = 0.0


def _ipc_base() -> Path:
    """Resolve IPC base dir from env (matches OCaml convention)."""
    return Path(os.environ.get("IPC_BASE_DIR", "/tmp/sibyl-dx"))


def _read_stress_artifact(
    filename: str,
    base_dir: str | os.PathLike | None = None,
) -> StressHeadroomEntry | None:
    """Read a ``{source}.json`` artifact.

    Returns ``None`` on any of: file missing, unreadable, malformed JSON,
    or schema mismatch. Dashboard callers want a single fail-soft path,
    so we never raise on a parse error.
    """
    path = (Path(base_dir) if base_dir is not None else _ipc_base()) / filename
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("festina_artifacts: read failed for %s: %s", path, exc)
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning("festina_artifacts: malformed JSON in %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        return None

    scores_obj = data.get("scores")
    scores: dict[str, float] = {}
    if isinstance(scores_obj, dict):
        for ticker, body in scores_obj.items():
            if not isinstance(ticker, str):
                continue
            # OCaml emits ``{"tail_headroom": <float>}`` per ticker.
            if isinstance(body, dict):
                val = body.get("tail_headroom")
            else:
                val = body
            if val is None:
                continue
            try:
                fv = float(val)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if fv != fv:  # NaN guard
                continue
            scores[ticker] = fv

    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0

    return StressHeadroomEntry(
        as_of=str(data.get("as_of", "")),
        source=str(data.get("source", "")),
        scores=scores,
        file_mtime=mtime,
    )


def read_stress_headroom(
    base_dir: str | os.PathLike | None = None,
) -> StressHeadroomEntry | None:
    """Read the equity Festina stress_headroom artifact."""
    return _read_stress_artifact("stress_headroom.json", base_dir)


def read_es_stress_headroom(
    base_dir: str | os.PathLike | None = None,
) -> StressHeadroomEntry | None:
    """Read the ES futures stress_headroom artifact (FU2 PR-3, #387)."""
    return _read_stress_artifact("es_stress_headroom.json", base_dir)


@dataclass(frozen=True)
class StressSoakComparison:
    """Side-by-side view of equity vs ES stress_headroom artifacts.

    Surfaces the data the operator needs for the 7-day soak gate per
    ``docs/runbooks/es_bates_shadow_soak.md`` without requiring SSH +
    ``jq`` per day:

    - both artifacts' as_of + file mtime
    - both artifacts' scores (so the operator can compare per-ticker)
    - sign agreement: do the equity and ES tail_headroom values share a sign?
    - magnitude ratio: |ES| / |equity| (computed only when both are non-zero)
    """

    equity: StressHeadroomEntry | None
    es: StressHeadroomEntry | None

    @property
    def es_enabled(self) -> bool:
        """True iff the ES artifact exists (env flag is on AND OCaml ran)."""
        return self.es is not None

    @property
    def equity_mean(self) -> float | None:
        """Mean tail_headroom across equity tickers, or None when absent."""
        if self.equity is None or not self.equity.scores:
            return None
        vals = list(self.equity.scores.values())
        return sum(vals) / len(vals)

    @property
    def es_mean(self) -> float | None:
        """Mean tail_headroom across ES tickers (currently just 'ES')."""
        if self.es is None or not self.es.scores:
            return None
        vals = list(self.es.scores.values())
        return sum(vals) / len(vals)

    @property
    def sign_agreement(self) -> bool | None:
        """True if equity_mean + es_mean share a sign; None if either absent.

        Both at exactly zero counts as agreement (degenerate but consistent).
        """
        eq = self.equity_mean
        es = self.es_mean
        if eq is None or es is None:
            return None
        if eq == 0.0 and es == 0.0:
            return True
        if eq == 0.0 or es == 0.0:
            return False
        return (eq > 0) == (es > 0)

    @property
    def magnitude_ratio(self) -> float | None:
        """|es_mean| / |equity_mean|; None when equity_mean is 0 or absent."""
        eq = self.equity_mean
        es = self.es_mean
        if eq is None or es is None or eq == 0.0:
            return None
        return abs(es) / abs(eq)


def read_stress_soak_comparison(
    base_dir: str | os.PathLike | None = None,
) -> StressSoakComparison:
    """Read both artifacts in one call and bundle for dashboard display."""
    return StressSoakComparison(
        equity=read_stress_headroom(base_dir),
        es=read_es_stress_headroom(base_dir),
    )
