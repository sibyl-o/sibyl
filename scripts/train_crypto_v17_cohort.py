"""Train the v17 crypto cohort end-to-end.

Phase 1b of the v17 cohort training plan (
``.serena/memories/plans/2026-05-17_v17-cohort-training.md``).

Loads crypto training samples via the standard pipeline
(``sibyl.domains.crypto.data.store.CryptoDataStore`` +
``sibyl.domains.crypto.features.extractor.CryptoFeatureExtractor`` +
``sibyl.domains.crypto.training.sample_generation.generate_samples``),
then dispatches to
``sibyl.domains.crypto.cohort_training.train_and_register`` once per
architecture in ``--arch``. Output: trained models under
``--output-root/<model_id>/<arch_subdir>/`` and a registry entry per
architecture with ``status=experimental``.

Idempotent: re-running skips already-registered architectures unless
``--overwrite`` is passed. Use ``--dry-run`` to print the plan without
loading data or training.

Usage
-----

.. code-block:: bash

    # All 5 architectures, default data + hyperparams
    uv run python scripts/train_crypto_v17_cohort.py

    # One arch with overridden epochs
    uv run python scripts/train_crypto_v17_cohort.py \\
        --arch tft --n-epochs 60

    # Print plan only
    uv run python scripts/train_crypto_v17_cohort.py --dry-run

    # Force retrain (e.g. after sample-gen change)
    uv run python scripts/train_crypto_v17_cohort.py --arch mamba --overwrite

The matching ``scripts/seed_crypto_v17_cohort.py`` (PR #158) registers
the tournament ChallengerSpecs whose ``model_id_filter`` lines up with
the model_ids this script writes. Run order: seed first (cheap, just
spec rows), then train (this script, slow). Either order is safe — a
seeded but un-trained challenger just shows ``n=0`` on the leaderboard
until training lands.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.cohort_training import (
    SUPPORTED_ARCHITECTURES,
    default_model_id,
    train_and_register,
)
from sibyl.models.registry import ModelEntry, ModelRegistry

logger = logging.getLogger(__name__)


# Sample-generation defaults — kept conservative so a fresh run on a
# small data dir produces a useful frame quickly. Operators can widen
# these via CLI flags after first verifying the cohort wiring end-to-end.
DEFAULT_ASSETS: tuple[str, ...] = ("BTC", "ETH")
DEFAULT_STRIKE_PCTS: tuple[float, ...] = (0.95, 1.00, 1.05)
DEFAULT_EXPIRY_DAYS: tuple[int, ...] = (1, 7, 30)
DEFAULT_INTERVAL: str = "1h"


def _build_samples(
    *,
    data_dir: Path,
    interval: str,
    assets: list[str],
    strike_pcts: list[float],
    expiry_days: list[int],
    min_availability_pct: float = 50.0,
    max_bars: int | None = None,
) -> tuple[Any, list[str]]:
    """Build the labeled samples DataFrame + feature column list.

    Imported lazily because the crypto data/extractor stack pulls in
    pandas+pyarrow chains that we don't want eagerly loaded on a
    ``--dry-run`` invocation.
    """
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    from sibyl.domains.crypto.training.sample_generation import generate_samples

    store = CryptoDataStore(str(data_dir))
    # CryptoFeatureExtractor.__init__ is kwargs-only and does NOT take a
    # store reference (store is passed separately to generate_samples).
    # The Phase 1 PR called this incorrectly; the dry-run path doesn't
    # exercise it (--dry-run skips _build_samples entirely) so unit tests
    # passed but the first real-data run crashed on gmk at 2026-05-18.
    extractor = CryptoFeatureExtractor(interval=interval)
    samples = generate_samples(
        store=store,
        extractor=extractor,
        interval=interval,
        assets=assets,
        strike_pcts=strike_pcts,
        expiry_days=expiry_days,
        max_bars=max_bars,
    )
    if samples.empty:
        raise RuntimeError(
            f"sample_generation returned 0 rows from {data_dir} "
            f"(interval={interval}, assets={assets}). "
            "Verify the data dir has parquet files and try a wider expiry/strike grid."
        )

    # Start with every feature the extractor declares — same baseline as
    # the parent trainer. Drop the columns we know aren't features
    # (label, timestamp, contract metadata that's already encoded in the
    # feature set as moneyness/tte_days).
    declared = list(extractor.feature_names())
    available = [c for c in declared if c in samples.columns]
    if not available:
        raise RuntimeError(
            "feature extractor declared no overlap with samples columns — "
            "samples schema may have drifted, abort before training."
        )

    available = _apply_availability_filter(samples, available, min_availability_pct)
    return samples, available


def _apply_availability_filter(
    samples: Any,
    feature_cols: list[str],
    min_availability_pct: float,
) -> list[str]:
    """Drop features below ``min_availability_pct`` non-null in the panel.

    The NaN-floor fix. The crypto panel has ~90 of 209 features at <=1%
    availability (llm/kol/kalshi/econ/hmm/vol-surface dicts never hydrated at
    train time, + paid feeds) and ~18 more sparse. The DL nets call
    ``torch.nan_to_num(nan=0.0)``, so those dead columns become CONSTANT-ZERO
    inputs that dilute the ~101 genuinely-populated features ~2:1 with noise —
    the trained experts then emit near-0.5 probabilities (Brier IC mechanically
    ~0.75, indistinguishable from coin-flips). Dropping the dead/sparse columns
    lets the cohort train on real signal only. The distribution is bimodal
    (full >=99% vs dead <=1%, nothing in 50-99% on the 2026-05-31 panel), so a
    50% cut is a clean separation. ``min_availability_pct=0`` disables it
    (train on all declared features, old behaviour).
    """
    if min_availability_pct <= 0:
        return feature_cols

    from sibyl.domains.crypto.training.sample_generation import (
        feature_availability_report,
    )

    report = feature_availability_report(samples, feature_cols)
    kept = [
        c
        for c in feature_cols
        if report.get(c, {}).get("available_pct", 0.0) >= min_availability_pct
    ]
    dropped = [c for c in feature_cols if c not in kept]
    if dropped:
        logger.info(
            "availability filter: dropped %d/%d features below %.0f%% non-null "
            "(kept %d); dropped sample: %s",
            len(dropped),
            len(feature_cols),
            min_availability_pct,
            len(kept),
            sorted(dropped)[:8],
        )
    if not kept:
        raise RuntimeError(
            f"availability filter at {min_availability_pct}% dropped ALL features — "
            "panel may be empty/corrupt; lower --min-availability-pct or check data."
        )
    return kept


def _build_train_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """Translate CLI flags into trainer kwargs.

    Only flags the user explicitly set are passed through; the helper
    layer (`cohort_training._build_train_kwargs`) then merges these
    over per-arch defaults from ARCH_SPEC.
    """
    kwargs: dict[str, Any] = {}
    if args.n_epochs is not None:
        kwargs["n_epochs"] = args.n_epochs
    if args.lookback is not None:
        kwargs["lookback"] = args.lookback
    if args.batch_size is not None:
        kwargs["batch_size"] = args.batch_size
    return kwargs


def run_cohort(
    *,
    architectures: list[str],
    sample_df: Any,
    feature_cols: list[str],
    output_root: Path,
    registry: ModelRegistry,
    train_kwargs: dict[str, Any],
    overwrite: bool,
    cohort_version: str,
    dry_run: bool,
) -> list[dict[str, Any]]:
    """Train each architecture. Returns one result dict per arch.

    Decoupled from CLI for tests: pass a stub registry + a pre-built
    samples DataFrame and verify the dispatch pattern without running
    real training.
    """
    results: list[dict[str, Any]] = []
    for arch in architectures:
        model_id = default_model_id(arch, cohort_version=cohort_version)
        existing = registry.get(model_id)
        if existing is not None and not overwrite:
            results.append(
                {
                    "architecture": arch,
                    "model_id": model_id,
                    "status": "already-trained",
                    "path": existing.path,
                }
            )
            logger.info("skip:%s already registered as %s", arch, model_id)
            continue
        if dry_run:
            results.append(
                {
                    "architecture": arch,
                    "model_id": model_id,
                    "status": "would-train",
                    "path": str(output_root / model_id),
                }
            )
            logger.info("dry-run:%s would train → %s", arch, model_id)
            continue
        entry: ModelEntry = train_and_register(
            architecture=arch,
            sample_df=sample_df,
            feature_cols=feature_cols,
            model_id=model_id,
            output_root=output_root,
            registry=registry,
            train_kwargs=train_kwargs,
            overwrite=overwrite,
        )
        results.append(
            {
                "architecture": arch,
                "model_id": entry.model_id,
                "status": "trained",
                "path": entry.path,
                "n_features": entry.n_features,
            }
        )
    return results


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--arch",
        action="append",
        choices=sorted(SUPPORTED_ARCHITECTURES),
        help="Architecture to train (repeatable). Default: all 5.",
    )
    p.add_argument(
        "--cohort-version",
        default="v17",
        help="Cohort version tag (default: v17). Bump for v18 cohort runs.",
    )
    p.add_argument(
        "--data-dir",
        default="data/crypto",
        help="Path to the crypto data parquet root (default: data/crypto).",
    )
    p.add_argument(
        "--output-root",
        default="models",
        help="Parent dir for trained model dirs (default: models).",
    )
    p.add_argument(
        "--registry-path",
        default="models/registry.json",
        help="Path to the JSON model registry (default: models/registry.json).",
    )
    p.add_argument("--interval", default=DEFAULT_INTERVAL, help="Bar interval (default: 1h).")
    p.add_argument(
        "--min-availability-pct",
        type=float,
        default=50.0,
        help=(
            "Drop features below this %% non-null in the sample panel before "
            "training (default: 50). The crypto panel has ~90/209 features at "
            "<=1%% availability (unhydrated dicts + paid feeds); the DL nets "
            "nan_to_num those to constant 0.0, diluting the ~101 real features "
            "with noise so experts emit near-0.5 (coin-flip Brier IC ~0.75). "
            "Pass 0 to disable (train on all declared features, old behaviour)."
        ),
    )
    p.add_argument(
        "--asset",
        action="append",
        help=f"Asset to include (repeatable). Default: {list(DEFAULT_ASSETS)}.",
    )
    p.add_argument(
        "--strike-pct",
        action="append",
        type=float,
        help=(
            f"Strike percentage to label against (repeatable). "
            f"Default: {list(DEFAULT_STRIKE_PCTS)}."
        ),
    )
    p.add_argument(
        "--expiry-days",
        action="append",
        type=int,
        help=(f"Expiry horizon in days (repeatable). Default: {list(DEFAULT_EXPIRY_DAYS)}."),
    )
    p.add_argument(
        "--n-epochs",
        type=int,
        default=None,
        help="Override trainer n_epochs (default: per-arch from ARCH_SPEC).",
    )
    p.add_argument(
        "--lookback",
        type=int,
        default=None,
        help="Override trainer lookback (default: per-arch from ARCH_SPEC).",
    )
    p.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Override trainer batch_size (default: per-arch from ARCH_SPEC).",
    )
    p.add_argument(
        "--overwrite",
        action="store_true",
        help="Force retrain even if a model_id is already registered.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print plan; do not load data or train.",
    )
    p.add_argument(
        "--max-samples",
        type=int,
        default=None,
        help=(
            "Cap the training sample count at the N most-recent rows after "
            "generate_samples returns. Use this to avoid the 54 GB OOM seen "
            "in the 2026-05-19 full-grid cohort run (872k samples × 24-lookback "
            "× 214 features ≈ 17.9 GB input tensor alone, multiplied 3-4× by "
            "torch buffers). Sized for a single 30 GB MemoryMax cap: ~150000 "
            "is a safe starting point on the gmk box for the heavier archs. "
            "NOTE: the weekly retrain unit (sibyl-retrain-dl-experts.service) "
            "caps at MemoryMax=12G, so scripts/retrain_dl_experts_weekly.sh uses "
            "~40000, sized against the BINDING arch (wavenet, 2x lookback) "
            "using this formula, not a flat rescale of the 30G number — do "
            "not copy the 30 GB number into a 12G context (OPS #2408). "
            "Default: no cap. Slice keeps the tail (newest rows), which is "
            "temporally correct for the train/cal split the cohort trainer "
            "does internally."
        ),
    )
    p.add_argument(
        "--samples-cache",
        type=str,
        default=None,
        help=(
            "Path to a parquet file caching the labeled sample frame. When "
            "the file exists, skip generate_samples + read the cache; when "
            "it doesn't, generate samples as usual + write the cache. Lets "
            "operators run 5 per-arch invocations (one per process, each "
            "releasing memory on exit) without paying the 6+ hour sample-gen "
            "cost 5 times. Closes the OOM aftermath of 2026-05-21: the "
            "single-invocation run hit 73 GB working set (30 GB mem + 42.9 GB "
            "swap) when memory accumulated across arches; per-arch processes "
            "release everything between, but only if sample-gen doesn't "
            "dominate."
        ),
    )
    p.add_argument(
        "--max-input-bars",
        type=int,
        default=None,
        help=(
            "Limit sample generation to the most recent N bars per asset. "
            "Only applies to fresh generation (cache miss / --samples-only). "
            "Sets start_idx = max(90, n_bars - N) so the feature-extraction "
            "loop covers at most N labeled bars instead of the full history. "
            "Use to bound sample-gen time as the dataset grows. The one "
            "measured data point (gmk CPU, 2026-05-18) is 54K bars per asset "
            "in ~3h, i.e. ~0.20 s/bar; extrapolating linearly, 6000 bars over "
            "2 assets is ~40 min (OPS #2877). "
            "Default: no limit (process all bars). "
            "The weekly retrain service uses SIBYL_DL_COHORT_MAX_INPUT_BARS "
            "(default 6000) to stay inside its 1h per-phase sample-gen "
            "timeout (OPS #2894 moved TimeoutStartSec to 10h and added the "
            "tighter per-phase caps). NOTE this is a modeling knob as well as "
            "an ops cap — at the 1h default interval 6000 bars is ~8 months "
            "of history per asset — but --max-samples binds first: see the "
            "sizing block in scripts/retrain_dl_experts_weekly.sh."
        ),
    )
    p.add_argument(
        "--samples-only",
        action="store_true",
        help=(
            "Generate samples (writing --samples-cache if provided) then exit "
            "without training. Useful for warming the cache from a dedicated "
            "long-running sample-gen job before launching per-arch trainers."
        ),
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit one JSON summary line as the final stdout line (routine consumption).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    architectures = args.arch if args.arch else sorted(SUPPORTED_ARCHITECTURES)
    assets = args.asset if args.asset else list(DEFAULT_ASSETS)
    strike_pcts = args.strike_pct if args.strike_pct else list(DEFAULT_STRIKE_PCTS)
    expiry_days = args.expiry_days if args.expiry_days else list(DEFAULT_EXPIRY_DAYS)

    output_root = Path(args.output_root)
    registry = ModelRegistry(path=args.registry_path)

    if args.dry_run:
        # Skip data load + extractor build entirely on dry-run; the plan
        # is just "which architectures would train, to which model_id".
        sample_df = None
        feature_cols: list[str] = []
    else:
        cache_path = Path(args.samples_cache) if args.samples_cache else None
        if cache_path is not None and cache_path.is_file():
            # Cache-hit path. Skip generate_samples entirely + read the
            # parquet. Feature_cols is re-derived from the extractor's
            # declared feature_names ∩ cached columns so a stale cache
            # against a newer extractor schema still narrows correctly
            # rather than crashing on missing features mid-train.
            import pandas as pd

            from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

            logger.info("loading samples from cache: %s", cache_path)
            sample_df = pd.read_parquet(cache_path)
            extractor = CryptoFeatureExtractor(interval=args.interval)
            feature_cols = [c for c in extractor.feature_names() if c in sample_df.columns]
            if not feature_cols:
                raise RuntimeError(
                    f"cache {cache_path} has no overlap with extractor.feature_names() — "
                    "probably trained against a different extractor version. "
                    "Delete the cache and re-run to regenerate."
                )
            # Same availability filter as the fresh-build path, so a cached
            # re-run doesn't silently bypass the NaN-floor fix.
            feature_cols = _apply_availability_filter(
                sample_df, feature_cols, args.min_availability_pct
            )
        else:
            logger.info(
                "loading samples: data_dir=%s interval=%s assets=%s strike_pcts=%s expiry_days=%s",
                args.data_dir,
                args.interval,
                assets,
                strike_pcts,
                expiry_days,
            )
            sample_df, feature_cols = _build_samples(
                data_dir=Path(args.data_dir),
                interval=args.interval,
                assets=assets,
                strike_pcts=strike_pcts,
                expiry_days=expiry_days,
                min_availability_pct=args.min_availability_pct,
                max_bars=args.max_input_bars,
            )
            if cache_path is not None:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                # Compression is on by default in pandas via pyarrow;
                # explicit `snappy` so behavior matches the parquet
                # writes everywhere else in the codebase.
                sample_df.to_parquet(cache_path, compression="snappy", index=False)
                logger.info("samples cached to: %s", cache_path)

        # Restore the time ordering the rest of this pipeline assumes (#2154).
        #
        # `generate_samples` returns an ASSET-MAJOR frame, not a time-ordered
        # one: `all_rows` accumulates inside `for asset in assets:` and is only
        # ever sorted WITHIN an asset, so the layout is
        # [BTC in time order..., ETH in time order...]. Two downstream readers
        # treat it as time-major and were silently wrong:
        #   * the --max-samples trim below, whose tail slice kept the LAST
        #     ASSET rather than the newest rows (at MAX_SAMPLES=40000 that
        #     discarded BTC almost entirely); and
        #   * `cohort_training._split_train_cal`, whose docstring asserts
        #     "already time-sorted upstream (generate_samples sorts by as_of)"
        #     — it does not — so its "temporal" 80/20 E12 calibration split
        #     was splitting on ASSET, training on one and calibrating on the
        #     other.
        # Sorting is what makes both of those statements true; it is the
        # documented intent, not a new policy.
        #
        # Sorted HERE rather than inside generate_samples so the fix also
        # covers a cache written by an older build (every arch re-sorts on
        # load), and unconditionally rather than inside the trim guard so the
        # split is fixed even on a run that never trims.
        #
        # Stable (mergesort): the 18 rows sharing an `as_of` (2 assets x 3
        # strikes x 3 expiries) keep their generation order, so the frame is
        # reproducible run-to-run.
        if "as_of" not in sample_df.columns:
            raise RuntimeError(
                "sample frame has no 'as_of' column, so it cannot be time-ordered. "
                "Every row emitted by generate_samples carries one; a frame without "
                "it is not a v17 cohort sample frame. Refusing to run rather than "
                "trim/split an asset-major frame as if it were chronological (#2154). "
                f"columns={list(sample_df.columns)[:12]}..."
            )
        sample_df = sample_df.sort_values("as_of", kind="mergesort").reset_index(drop=True)

        logger.info("samples: n_rows=%d n_features=%d", len(sample_df), len(feature_cols))

        if args.samples_only:
            logger.info("--samples-only: skipping training; exiting 0.")
            if args.json:
                print(
                    json.dumps(
                        {
                            "samples_only": True,
                            "n_rows": len(sample_df),
                            "n_features": len(feature_cols),
                            "cache_path": str(cache_path) if cache_path else None,
                        }
                    )
                )
            return 0

        if args.max_samples is not None and args.max_samples < len(sample_df):
            # Keep the tail — newest rows. Only true because of the `as_of`
            # sort above (#2154); on an asset-major frame this slice kept the
            # last asset. Two reasons for taking the tail rather than a
            # uniform subsample:
            #   1. The cohort_training trainer does a temporal 80/20 split
            #      internally for E12 beta calibration; keeping the tail
            #      maximizes overlap with the distribution the predictor
            #      will see post-promotion.
            #   2. The OOM problem is sample-count × lookback × features.
            #      Slicing rows hits the dominant term linearly; subsampling
            #      uniformly would also work but breaks the temporal
            #      contiguity sequence-build assumes.
            # NOTE: the tail is now shared across assets, so at a fixed
            # --max-samples it spans FEWER distinct bars than it did while the
            # bug was live (40000 rows = ~2222 hourly bars of both assets,
            # where it was ~4444 bars of one). Raise --max-samples, not
            # --max-input-bars, to buy back time depth.
            original = len(sample_df)
            sample_df = sample_df.iloc[-args.max_samples :].reset_index(drop=True)
            # Report the retained asset count: it is the cheapest standing
            # check that the tail is still cross-sectional (#2154 showed as
            # n_assets=1 in a log nobody was reading for it).
            n_assets_kept = sample_df["asset"].nunique() if "asset" in sample_df.columns else -1
            logger.info(
                "max_samples cap: trimmed n_rows=%d → %d "
                "(kept newest by as_of; n_assets=%d, as_of %s..%s)",
                original,
                len(sample_df),
                n_assets_kept,
                sample_df["as_of"].iloc[0],
                sample_df["as_of"].iloc[-1],
            )

    results = run_cohort(
        architectures=architectures,
        sample_df=sample_df,
        feature_cols=feature_cols,
        output_root=output_root,
        registry=registry,
        train_kwargs=_build_train_kwargs(args),
        overwrite=args.overwrite,
        cohort_version=args.cohort_version,
        dry_run=args.dry_run,
    )

    for r in results:
        print(f"{r['status']}:{r['architecture']}={r['model_id']}")

    if args.json:
        print(
            json.dumps(
                {
                    "dry_run": args.dry_run,
                    "overwrite": args.overwrite,
                    "cohort_version": args.cohort_version,
                    "architectures": architectures,
                    "n_trained": sum(1 for r in results if r["status"] == "trained"),
                    "n_skipped": sum(1 for r in results if r["status"] == "already-trained"),
                    "n_would_train": sum(1 for r in results if r["status"] == "would-train"),
                    "results": results,
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
