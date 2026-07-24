"""Dry-run projector for the P0 shadow soak.

Logs the GitHub-issue action it WOULD take and appends it to a jsonl sink for
the replay harness to assert against. Writes NOTHING to GitHub. The real
projector (P1) replaces this behind the same `.project(action)` interface.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_SINK = "data/incidents/dryrun_projection.jsonl"


class DryRunProjector:
    def __init__(self, *, sink_path: str | None = None) -> None:
        self._sink = Path(sink_path or _DEFAULT_SINK)

    def project(self, action: dict[str, Any]) -> None:
        logger.info("[incident dry-run] would %s: %s", action.get("action"), action)
        try:
            self._sink.parent.mkdir(parents=True, exist_ok=True)
            with self._sink.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(action, default=str) + "\n")
        except Exception:  # noqa: BLE001 — dry-run sink is best-effort
            logger.warning("dry-run projection sink write failed", exc_info=True)
