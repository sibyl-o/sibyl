"""Centralized feature management with versioning, lineage, and cross-domain sharing.

Parquet-backed storage with a JSON metadata catalog. Follows the same
read-modify-write pattern as ``sibyl.models.registry`` for thread-safe
catalog updates (write to ``.tmp`` then atomic rename).

Storage layout::

    data/feature_store/
      catalog.json           # Master catalog (list of FeatureMetadata dicts)
      lineage.json           # All lineage records
      crypto/
        crypto_ohlcv_base/
          v1.parquet
          v2.parquet
      nfl/
        nfl_game_features/
          v1.parquet
      shared/
        macro_features/
          v1.parquet
"""

from __future__ import annotations

import fcntl
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Acquire an exclusive file lock on *path*.lock for the duration of the block.

    The lock file is created if it does not exist.  The lock is always
    released in the ``finally`` block so that crashes cannot leave stale locks.
    """
    lock_path = path.with_name(path.name + ".lock")
    lock_fd = open(lock_path, "w")  # noqa: SIM115
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class FeatureStoreConfig:
    """Configuration for the feature store."""

    store_dir: str = "data/feature_store"
    catalog_file: str = "catalog.json"
    max_versions: int = 10
    enable_lineage: bool = True


# ---------------------------------------------------------------------------
# Metadata & Lineage dataclasses
# ---------------------------------------------------------------------------


@dataclass
class FeatureMetadata:
    """Metadata for a single versioned feature set."""

    name: str
    domain: str
    version: int
    created_at: str
    description: str
    feature_names: list[str]
    n_features: int
    n_rows: int
    dtype_map: dict[str, str]
    extractor_class: str = ""
    tags: list[str] = field(default_factory=list)
    parent_version: int | None = None
    source_domains: list[str] | None = None
    # Original DSL formula for autopilot/hypothesis-materialized candidates.
    # When present, the feature can be re-evaluated against fresh training
    # data at retrain time (avoids the cached-parquet row-alignment problem).
    # None for non-formula features (e.g. extractor-emitted base features).
    formula: str | None = None


@dataclass
class FeatureLineage:
    """Records which model consumed which feature set version."""

    feature_set_name: str
    feature_set_version: int
    model_id: str
    model_version: int
    used_at: str
    n_features_used: int
    features_used: list[str]


# ---------------------------------------------------------------------------
# FeatureStore
# ---------------------------------------------------------------------------


class FeatureStore:
    """Parquet-backed feature store with versioning, lineage, and cross-domain lookup.

    Parameters
    ----------
    config:
        Store configuration (directory paths, max versions, lineage toggle).
    """

    def __init__(self, config: FeatureStoreConfig | None = None) -> None:
        self._config = config or FeatureStoreConfig()
        self._store_dir = Path(self._config.store_dir)
        self._catalog_path = self._store_dir / self._config.catalog_file
        self._lineage_path = self._store_dir / "lineage.json"

        self._store_dir.mkdir(parents=True, exist_ok=True)

        self._catalog: list[dict[str, Any]] = self._load_json(self._catalog_path, default=[])
        self._lineage: list[dict[str, Any]] = self._load_json(self._lineage_path, default=[])

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def register(
        self,
        name: str,
        df: pd.DataFrame,
        *,
        domain: str,
        description: str,
        extractor_class: str = "",
        tags: list[str] | None = None,
        source_domains: list[str] | None = None,
        formula: str | None = None,
    ) -> FeatureMetadata:
        """Save a DataFrame as a versioned parquet file and catalog it.

        Parameters
        ----------
        name:
            Logical name for this feature set (e.g. ``"crypto_ohlcv_base"``).
        df:
            Feature DataFrame to persist.
        domain:
            Owning domain (``"crypto"``, ``"nfl"``, ``"shared"``, etc.).
        description:
            Human-readable description of the feature set.
        extractor_class:
            Fully-qualified class name of the extractor that produced *df*.
        tags:
            Searchable tags (e.g. ``["technical", "fundamental"]``).
        source_domains:
            If this feature set draws from other domains, list them here.

        Returns
        -------
        FeatureMetadata
            The metadata entry that was written to the catalog.
        """
        version = self._next_version(name)
        parquet_dir = self._store_dir / domain / name
        parquet_dir.mkdir(parents=True, exist_ok=True)
        parquet_path = parquet_dir / f"v{version}.parquet"

        df.to_parquet(parquet_path, index=False)

        feature_names = list(df.columns)
        dtype_map = {col: str(dtype) for col, dtype in df.dtypes.items()}

        meta = FeatureMetadata(
            name=name,
            domain=domain,
            version=version,
            created_at=datetime.now(UTC).isoformat(),
            description=description,
            feature_names=feature_names,
            n_features=len(feature_names),
            n_rows=len(df),
            dtype_map=dtype_map,
            extractor_class=extractor_class,
            tags=tags or [],
            parent_version=version - 1 if version > 1 else None,
            source_domains=source_domains,
            formula=formula,
        )

        with _file_lock(self._catalog_path):
            self._catalog.append(asdict(meta))
            self._save_json(self._catalog_path, self._catalog)
        logger.info(
            "Registered feature set %s v%d (%d features, %d rows)",
            name,
            version,
            meta.n_features,
            meta.n_rows,
        )
        return meta

    def get(self, name: str, version: int | None = None) -> pd.DataFrame:
        """Load a feature set as a DataFrame.

        Parameters
        ----------
        name:
            Feature set name.
        version:
            Specific version to load.  ``None`` returns the latest version.

        Raises
        ------
        KeyError
            If the feature set or version does not exist.
        """
        meta = self.get_metadata(name, version=version)
        parquet_path = self._store_dir / meta.domain / name / f"v{meta.version}.parquet"
        if not parquet_path.exists():
            msg = f"Parquet file missing for {name} v{meta.version}: {parquet_path}"
            raise FileNotFoundError(msg)
        return pd.read_parquet(parquet_path)

    def get_metadata(self, name: str, version: int | None = None) -> FeatureMetadata:
        """Retrieve catalog metadata without loading the data.

        Parameters
        ----------
        name:
            Feature set name.
        version:
            Specific version.  ``None`` returns the latest version.

        Raises
        ------
        KeyError
            If the feature set (or specific version) is not cataloged.
        """
        matches = [e for e in self._catalog if e["name"] == name]
        if not matches:
            msg = f"Feature set '{name}' not found in catalog"
            raise KeyError(msg)
        if version is not None:
            versioned = [e for e in matches if e["version"] == version]
            if not versioned:
                msg = f"Feature set '{name}' version {version} not found"
                raise KeyError(msg)
            return self._dict_to_metadata(versioned[0])
        # Latest version
        latest = max(matches, key=lambda e: e["version"])
        return self._dict_to_metadata(latest)

    def list_features(
        self,
        domain: str | None = None,
        tags: list[str] | None = None,
    ) -> list[FeatureMetadata]:
        """List cataloged feature sets, optionally filtered.

        Parameters
        ----------
        domain:
            Filter to a single domain.
        tags:
            Filter to entries containing *all* specified tags.
        """
        results = list(self._catalog)
        if domain is not None:
            results = [e for e in results if e["domain"] == domain]
        if tags:
            tag_set = set(tags)
            results = [e for e in results if tag_set.issubset(set(e.get("tags", [])))]
        return [self._dict_to_metadata(e) for e in results]

    def record_lineage(
        self,
        feature_set_name: str,
        feature_set_version: int,
        model_id: str,
        model_version: int,
        features_used: list[str],
    ) -> FeatureLineage:
        """Record that a model consumed a specific feature set version.

        Returns the created :class:`FeatureLineage` entry.
        """
        lineage = FeatureLineage(
            feature_set_name=feature_set_name,
            feature_set_version=feature_set_version,
            model_id=model_id,
            model_version=model_version,
            used_at=datetime.now(UTC).isoformat(),
            n_features_used=len(features_used),
            features_used=features_used,
        )
        with _file_lock(self._lineage_path):
            self._lineage.append(asdict(lineage))
            self._prune_lineage()
            if self._config.enable_lineage:
                self._save_json(self._lineage_path, self._lineage)
        return lineage

    def get_lineage(
        self,
        feature_set_name: str | None = None,
        model_id: str | None = None,
    ) -> list[FeatureLineage]:
        """Query lineage records by feature set name, model ID, or both."""
        results = list(self._lineage)
        if feature_set_name is not None:
            results = [r for r in results if r["feature_set_name"] == feature_set_name]
        if model_id is not None:
            results = [r for r in results if r["model_id"] == model_id]
        return [self._dict_to_lineage(r) for r in results]

    def compare(self, name: str, version_a: int, version_b: int) -> dict[str, Any]:
        """Compare two versions of a feature set.

        Returns a dict with keys ``added``, ``removed``, ``common``,
        ``n_rows_a``, ``n_rows_b``, ``n_rows_diff``.
        """
        meta_a = self.get_metadata(name, version=version_a)
        meta_b = self.get_metadata(name, version=version_b)
        set_a = set(meta_a.feature_names)
        set_b = set(meta_b.feature_names)
        return {
            "added": sorted(set_b - set_a),
            "removed": sorted(set_a - set_b),
            "common": sorted(set_a & set_b),
            "n_rows_a": meta_a.n_rows,
            "n_rows_b": meta_b.n_rows,
            "n_rows_diff": meta_b.n_rows - meta_a.n_rows,
        }

    def delete_old_versions(self, name: str, keep: int | None = None) -> int:
        """Delete old parquet files for *name*, keeping the newest *keep* versions.

        Parameters
        ----------
        keep:
            Number of versions to retain.  Defaults to ``config.max_versions``.

        Returns
        -------
        int
            Number of versions deleted.
        """
        keep = keep if keep is not None else self._config.max_versions
        matches = [e for e in self._catalog if e["name"] == name]
        if len(matches) <= keep:
            return 0

        sorted_matches = sorted(matches, key=lambda e: e["version"])
        to_delete = sorted_matches[: len(sorted_matches) - keep]
        deleted = 0
        with _file_lock(self._catalog_path):
            for entry in to_delete:
                domain = entry["domain"]
                ver = entry["version"]
                parquet_path = self._store_dir / domain / name / f"v{ver}.parquet"
                if parquet_path.exists():
                    parquet_path.unlink()
                self._catalog.remove(entry)
                deleted += 1

            self._save_json(self._catalog_path, self._catalog)
        logger.info("Deleted %d old version(s) of '%s' (kept %d)", deleted, name, keep)
        return deleted

    def auto_promote(
        self,
        candidate_name: str,
        evidence_history: list[Any],
        *,
        config: Any | None = None,
    ) -> Any:
        """Apply the auto-promotion rule for a candidate feature.

        Closes the candidate→production gap from the 2026-04-30 alpha
        audit. Decision is delegated to :func:`evaluate_promotion` (pure
        planner) so the rule itself is exhaustively unit-tested without
        touching disk; this method only handles tag-mutation when the
        decision is ``promote`` or ``deprecate``.

        Tags are *additive*: a promoted candidate keeps its
        ``["candidate", "llm", domain]`` tags and gains ``"adopted"``.
        Same for ``"deprecated"``. This preserves the audit trail of
        where the feature came from while making its current lifecycle
        state queryable via :meth:`list_features` filters.

        Args:
            candidate_name: Catalog name of the candidate feature set.
            evidence_history: Newest-LAST list of
                :class:`PromotionEvidence` rows accumulated across
                retrains.
            config: Optional :class:`PromotionConfig` override for
                thresholds.

        Returns:
            :class:`PromotionDecision` (action ``"promote"``,
            ``"deprecate"``, or ``"hold"``).
        """
        from sibyl.learning.feature_promotion import (
            PromotionConfig,
            evaluate_promotion,
        )

        meta = self.get_metadata(candidate_name)
        decision = evaluate_promotion(
            candidate_name,
            evidence_history,
            current_tags=meta.tags,
            config=config or PromotionConfig(),
        )

        if decision.action in ("promote", "deprecate") and decision.tag_changes:
            self._add_tags(candidate_name, meta.version, decision.tag_changes)
            logger.info(
                "auto_promote: %s %s (tags=%s, evidence=%d, streak=%d)",
                candidate_name,
                decision.action,
                decision.tag_changes,
                decision.evidence_count,
                decision.consecutive_passes,
            )
        return decision

    def _add_tags(self, name: str, version: int, new_tags: list[str]) -> None:
        """Append new tags to a catalog entry, dedup against existing."""
        with _file_lock(self._catalog_path):
            for entry in self._catalog:
                if entry["name"] == name and entry["version"] == version:
                    existing = list(entry.get("tags") or [])
                    merged = list(dict.fromkeys([*existing, *new_tags]))
                    entry["tags"] = merged
                    self._save_json(self._catalog_path, self._catalog)
                    return
            raise KeyError(f"Cannot tag {name} v{version}: not in catalog")

    def cross_domain_lookup(
        self,
        source_domain: str,
        target_domain: str,
    ) -> list[FeatureMetadata]:
        """Find feature sets from *source_domain* usable in *target_domain*.

        A feature set qualifies if:
        - It belongs to *source_domain*, OR
        - Its ``source_domains`` includes *source_domain* and its domain
          matches *target_domain*.
        """
        results: list[FeatureMetadata] = []
        for entry in self._catalog:
            entry_domain = entry["domain"]
            entry_sources = entry.get("source_domains") or []
            if entry_domain == source_domain:
                results.append(self._dict_to_metadata(entry))
            elif entry_domain == target_domain and source_domain in entry_sources:
                results.append(self._dict_to_metadata(entry))
        return results

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _prune_lineage(self, max_entries: int = 10000) -> None:
        """Keep only the most recent *max_entries* lineage records."""
        if len(self._lineage) > max_entries:
            n_trimmed = len(self._lineage) - max_entries
            self._lineage = self._lineage[-max_entries:]
            logger.info("Pruned %d oldest lineage entries (kept %d)", n_trimmed, max_entries)

    def _next_version(self, name: str) -> int:
        """Determine the next version number for a feature set."""
        versions = [e["version"] for e in self._catalog if e["name"] == name]
        return max(versions, default=0) + 1

    @staticmethod
    def _load_json(path: Path, default: Any = None) -> Any:
        """Load a JSON file, returning *default* if it doesn't exist."""
        if path.exists():
            return json.loads(path.read_text())
        return default if default is not None else {}

    @staticmethod
    def _save_json(path: Path, data: Any) -> None:
        """Atomically write JSON via tmp+rename."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
        tmp.rename(path)

    @staticmethod
    def _dict_to_metadata(d: dict[str, Any]) -> FeatureMetadata:
        return FeatureMetadata(
            name=d["name"],
            domain=d["domain"],
            version=d["version"],
            created_at=d["created_at"],
            description=d.get("description", ""),
            feature_names=d.get("feature_names", []),
            n_features=d.get("n_features", 0),
            n_rows=d.get("n_rows", 0),
            dtype_map=d.get("dtype_map", {}),
            extractor_class=d.get("extractor_class", ""),
            tags=d.get("tags", []),
            parent_version=d.get("parent_version"),
            source_domains=d.get("source_domains"),
            formula=d.get("formula"),
        )

    @staticmethod
    def _dict_to_lineage(d: dict[str, Any]) -> FeatureLineage:
        return FeatureLineage(
            feature_set_name=d["feature_set_name"],
            feature_set_version=d["feature_set_version"],
            model_id=d["model_id"],
            model_version=d["model_version"],
            used_at=d["used_at"],
            n_features_used=d["n_features_used"],
            features_used=d.get("features_used", []),
        )
