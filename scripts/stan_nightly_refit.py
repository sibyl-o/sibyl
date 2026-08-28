"""Nightly Stan model refit + posterior diagnostics.

Walks the five in-tree Stan models, compiles each one through cmdstanpy
(cached via mtime — we only recompile if the .stan file is newer than
the compiled binary), draws posterior samples, persists a summary
(Rhat / ESS / mean / sd) to ``data/stan_posteriors/``, and fires a
webhook alert if any chain looks unhealthy.

Convergence thresholds:

* ``Rhat <= 1.01``      — chains have mixed
* ``ESS  >= 400``       — minimum effective sample size per parameter

These are the defaults used elsewhere in the Sibyl Bayesian stack
(see ``src/sibyl/domains/economics/bayesian/``).

Each Stan model has its own data shape, so per-model synthetic data
generators live in ``_DATA_BUILDERS``.  When ``--mock`` is passed (the
default for this nightly job, since the on-disk model fits are part of
training jobs not the refit), we feed each model a small synthetic
batch sized so 4×2000 sampling completes in seconds.

Entry point:

    uv run python scripts/stan_nightly_refit.py run

Exit codes:

* ``0`` — all models converged (or cmdstanpy not installed → skipped).
* ``1`` — at least one model failed convergence checks.
* ``2`` — fatal error during compile or sample.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

import typer

logger = logging.getLogger("stan_nightly_refit")

app = typer.Typer(help="Nightly Stan model recompile + sample.", no_args_is_help=True)


# ---------------------------------------------------------------- paths


REPO_ROOT = Path(__file__).resolve().parent.parent

STAN_MODELS: dict[str, Path] = {
    "economics_regime_switching": (
        REPO_ROOT / "src/sibyl/domains/economics/bayesian/regime_switching.stan"
    ),
    "economics_regime_switching_distributional": (
        REPO_ROOT / "src/sibyl/domains/economics/bayesian/regime_switching_distributional.stan"
    ),
    "economics_single_regime_distributional": (
        REPO_ROOT / "src/sibyl/domains/economics/bayesian/single_regime_distributional.stan"
    ),
    "equities_sector_regime": (
        REPO_ROOT / "src/sibyl/domains/equities/bayesian/equities_sector_regime.stan"
    ),
    "mlb_hierarchical": (
        REPO_ROOT / "src/sibyl/domains/mlb/bayesian/mlb_hierarchical.stan"
    ),
}


# Convergence thresholds — match conventions from training Bayesian models.
RHAT_MAX = 1.01
ESS_MIN = 400.0


# ---------------------------------------------------------------- data builders


def _econ_regime_switching_data(rng: Any) -> dict[str, Any]:
    """Synthetic data for regime_switching.stan (2-regime logistic)."""
    n, p = 60, 4
    return {
        "N": n,
        "P": p,
        "K": 2,
        "X": rng.normal(0.0, 1.0, size=(n, p)).tolist(),
        "y": rng.integers(0, 2, size=n).tolist(),
    }


def _econ_regime_switching_distributional_data(rng: Any) -> dict[str, Any]:
    """Synthetic data for regime_switching_distributional.stan (2-regime continuous)."""
    n, p = 60, 4
    return {
        "N": n,
        "P": p,
        "K": 2,
        "X": rng.normal(0.0, 1.0, size=(n, p)).tolist(),
        "y": rng.normal(0.0, 1.0, size=n).tolist(),
    }


def _econ_single_regime_distributional_data(rng: Any) -> dict[str, Any]:
    """Synthetic data for single_regime_distributional.stan."""
    n, p = 60, 4
    return {
        "N": n,
        "P": p,
        "X": rng.normal(0.0, 1.0, size=(n, p)).tolist(),
        "y": rng.normal(0.0, 1.0, size=n).tolist(),
    }


def _equities_sector_regime_data(rng: Any) -> dict[str, Any]:
    """Synthetic data for equities_sector_regime.stan (2-regime sector logistic)."""
    n, p, n_sectors = 80, 4, 3
    return {
        "N": n,
        "P": p,
        "K": 2,
        "S": n_sectors,
        "sector": rng.integers(1, n_sectors + 1, size=n).tolist(),
        "X": rng.normal(0.0, 1.0, size=(n, p)).tolist(),
        "y": rng.integers(0, 2, size=n).tolist(),
    }


def _mlb_hierarchical_data(rng: Any) -> dict[str, Any]:
    """Synthetic data for mlb_hierarchical.stan (team-level home win)."""
    n_teams = 6
    n_games = 80
    return {
        "N": n_games,
        "T": n_teams,
        "home_team": rng.integers(1, n_teams + 1, size=n_games).tolist(),
        "away_team": rng.integers(1, n_teams + 1, size=n_games).tolist(),
        "home_win": rng.integers(0, 2, size=n_games).tolist(),
    }


_DATA_BUILDERS: dict[str, Callable[[Any], dict[str, Any]]] = {
    "economics_regime_switching": _econ_regime_switching_data,
    "economics_regime_switching_distributional": _econ_regime_switching_distributional_data,
    "economics_single_regime_distributional": _econ_single_regime_distributional_data,
    "equities_sector_regime": _equities_sector_regime_data,
    "mlb_hierarchical": _mlb_hierarchical_data,
}


# ---------------------------------------------------------------- result types


@dataclass
class ModelSummary:
    """Posterior diagnostics for a single Stan model fit."""

    model_name: str
    stan_path: str
    n_chains: int
    n_iter: int
    rhat_max: float
    ess_min: float
    diverged: int
    parameter_summary: dict[str, dict[str, float]] = field(default_factory=dict)
    converged: bool = True
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------- core


def _data_dir() -> Path:
    """Resolve the root data directory, honoring SIBYL_DATA_DIR."""
    override = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if override:
        return Path(override)
    return REPO_ROOT / "data"


def _is_recompile_needed(stan_path: Path) -> bool:
    """Cache check: recompile only if compiled binary is older than .stan source.

    cmdstanpy compiles to a sibling executable (no extension). If the
    binary is missing or older than the .stan file, recompile.
    """
    bin_path = stan_path.with_suffix("")
    if not bin_path.exists():
        return True
    return bin_path.stat().st_mtime < stan_path.stat().st_mtime


def _build_summary(
    model_name: str,
    stan_path: Path,
    fit: Any,
    n_chains: int,
    n_iter: int,
) -> ModelSummary:
    """Convert a cmdstanpy CmdStanMCMC fit into a ModelSummary."""
    # cmdstanpy.summary() returns a pandas DataFrame indexed by parameter.
    summary_df = fit.summary()
    cols = {c.lower(): c for c in summary_df.columns}

    # Tolerate naming variants across cmdstanpy versions.
    rhat_col = cols.get("r_hat") or cols.get("rhat")
    ess_col = cols.get("ess_bulk") or cols.get("n_eff") or cols.get("ess")
    mean_col = cols.get("mean")
    sd_col = cols.get("stddev") or cols.get("sd")

    rhat_max = 1.0
    ess_min = float("inf")
    parameter_summary: dict[str, dict[str, float]] = {}

    for param, row in summary_df.iterrows():
        # Skip log-prob and posterior-predictive bookkeeping rows from the summary
        if str(param).startswith("y_rep") or str(param) == "lp__":
            continue
        rhat = float(row[rhat_col]) if rhat_col else float("nan")
        ess = float(row[ess_col]) if ess_col else float("nan")
        mean = float(row[mean_col]) if mean_col else float("nan")
        sd = float(row[sd_col]) if sd_col else float("nan")
        parameter_summary[str(param)] = {
            "mean": mean,
            "sd": sd,
            "rhat": rhat,
            "ess": ess,
        }
        if rhat == rhat:  # not NaN
            rhat_max = max(rhat_max, rhat)
        if ess == ess:
            ess_min = min(ess_min, ess)

    if ess_min == float("inf"):
        ess_min = 0.0

    diverged = 0
    try:
        diag_df = fit.method_variables().get("divergent__")
        if diag_df is not None:
            import numpy as np

            diverged = int(np.asarray(diag_df).sum())
    except Exception:
        diverged = 0

    converged = (rhat_max <= RHAT_MAX) and (ess_min >= ESS_MIN)

    return ModelSummary(
        model_name=model_name,
        stan_path=str(stan_path),
        n_chains=n_chains,
        n_iter=n_iter,
        rhat_max=float(rhat_max),
        ess_min=float(ess_min),
        diverged=int(diverged),
        parameter_summary=parameter_summary,
        converged=converged,
    )


def _refit_one(
    model_name: str,
    stan_path: Path,
    *,
    n_chains: int,
    n_iter: int,
    seed: int,
) -> ModelSummary:
    """Compile (cached), sample, and summarize a single Stan model."""
    import cmdstanpy
    import numpy as np

    rng = np.random.default_rng(seed)

    builder = _DATA_BUILDERS.get(model_name)
    if builder is None:
        return ModelSummary(
            model_name=model_name,
            stan_path=str(stan_path),
            n_chains=n_chains,
            n_iter=n_iter,
            rhat_max=float("nan"),
            ess_min=float("nan"),
            diverged=0,
            converged=False,
            error=f"no synthetic data builder for {model_name}",
        )

    data = builder(rng)
    force_compile = _is_recompile_needed(stan_path)
    logger.info(
        "compiling Stan model name=%s force_compile=%s path=%s",
        model_name,
        force_compile,
        stan_path,
    )
    model = cmdstanpy.CmdStanModel(
        stan_file=str(stan_path),
        force_compile=force_compile,
    )

    logger.info(
        "sampling name=%s chains=%d iter=%d", model_name, n_chains, n_iter
    )
    fit = model.sample(
        data=data,
        chains=n_chains,
        iter_sampling=n_iter,
        iter_warmup=n_iter // 2,
        seed=seed,
        show_progress=False,
        show_console=False,
    )
    return _build_summary(model_name, stan_path, fit, n_chains, n_iter)


def _persist_summary(summary: ModelSummary, outfile: Path) -> None:
    outfile.parent.mkdir(parents=True, exist_ok=True)
    payload = summary.to_dict()
    payload["written_at"] = datetime.now(UTC).isoformat()
    outfile.write_text(json.dumps(payload, indent=2, default=str))


def _alert_unhealthy(summaries: list[ModelSummary]) -> None:
    """Fire a webhook for any failed convergence."""
    bad = [s for s in summaries if not s.converged]
    if not bad:
        return

    try:
        from sibyl.monitoring.webhooks import WebhookNotifier
    except Exception as exc:  # noqa: BLE001
        logger.warning("WebhookNotifier unavailable: %s", exc)
        return

    notifier = WebhookNotifier.from_env()
    details = {
        "n_unhealthy": len(bad),
        "models": [
            {
                "name": s.model_name,
                "rhat_max": s.rhat_max,
                "ess_min": s.ess_min,
                "error": s.error,
            }
            for s in bad
        ],
    }
    msg = (
        f"Stan nightly: {len(bad)} model(s) failed convergence "
        f"(Rhat>{RHAT_MAX} or ESS<{ESS_MIN})"
    )
    notifier.notify_sync("stan_convergence_failure", msg, details)


def run_nightly(
    *,
    n_chains: int = 4,
    n_iter: int = 2000,
    seed: int = 20260424,
    data_dir: Path | None = None,
    models: dict[str, Path] | None = None,
) -> list[ModelSummary]:
    """Top-level entry point. Returns one ModelSummary per Stan model.

    Importable for tests so we can swap ``models`` with a tiny fixture
    that compiles + samples in <1s.
    """
    out_dir = (data_dir or _data_dir()) / "stan_posteriors"
    out_dir.mkdir(parents=True, exist_ok=True)
    targets = models if models is not None else STAN_MODELS

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    summaries: list[ModelSummary] = []

    for name, path in targets.items():
        if not path.exists():
            logger.warning("Stan model missing name=%s path=%s", name, path)
            summaries.append(
                ModelSummary(
                    model_name=name,
                    stan_path=str(path),
                    n_chains=n_chains,
                    n_iter=n_iter,
                    rhat_max=float("nan"),
                    ess_min=float("nan"),
                    diverged=0,
                    converged=False,
                    error="stan_file_missing",
                )
            )
            continue

        try:
            summary = _refit_one(
                name, path, n_chains=n_chains, n_iter=n_iter, seed=seed
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Stan refit failed name=%s", name)
            summary = ModelSummary(
                model_name=name,
                stan_path=str(path),
                n_chains=n_chains,
                n_iter=n_iter,
                rhat_max=float("nan"),
                ess_min=float("nan"),
                diverged=0,
                converged=False,
                error=f"{type(exc).__name__}: {exc}",
            )

        summaries.append(summary)
        outfile = out_dir / f"{name}_{today}.json"
        _persist_summary(summary, outfile)
        logger.info(
            "wrote summary name=%s rhat_max=%.4f ess_min=%.1f converged=%s -> %s",
            name,
            summary.rhat_max,
            summary.ess_min,
            summary.converged,
            outfile,
        )

    _alert_unhealthy(summaries)
    return summaries


# ---------------------------------------------------------------- typer entrypoint


@app.callback()
def _root() -> None:
    """Nightly Stan model recompile + sample (T2.1).

    Forces Typer to expose ``run`` as a subcommand instead of
    collapsing the single-command app.
    """


@app.command("run")
def cli_run(
    chains: int = typer.Option(4, "--chains", help="Number of MCMC chains."),
    iters: int = typer.Option(2000, "--iters", help="Sampling iterations per chain."),
    seed: int = typer.Option(20260424, "--seed", help="PRNG seed."),
) -> None:
    """Refit all five in-tree Stan models and persist posteriors."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        import cmdstanpy  # noqa: F401
    except ImportError:
        typer.echo("cmdstanpy not installed; skipping nightly Stan refit.", err=True)
        raise typer.Exit(code=0)

    summaries = run_nightly(n_chains=chains, n_iter=iters, seed=seed)

    bad = [s for s in summaries if not s.converged]
    if any(s.error for s in bad):
        # Fatal compile/sample error → exit 2.
        raise typer.Exit(code=2)
    if bad:
        # Sampled fine but didn't converge → exit 1.
        raise typer.Exit(code=1)


if __name__ == "__main__":  # pragma: no cover
    app()
