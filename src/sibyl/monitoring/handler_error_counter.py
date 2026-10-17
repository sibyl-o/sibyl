"""Per-section handler-error counter (audit R-P2-4).

The 2026-05-13 audit (`docs/audits/2026-05-13/00-logging-traceability-audit.md`
§9 P2) flagged that operator visibility into handler errors was zero:
``_safe_error()`` in ``portal_routes.py:1324`` logs to structlog but
emits nothing operator-facing, and bare ``except → return {}``
swallowing patterns hide silently behind otherwise-working panels.

This module provides a tiny singleton counter that two distinct call
sites bump:

  1. The :class:`sibyl.monitoring.middleware.handler_errors.HandlerErrorCountMiddleware`
     ASGI middleware bumps on every uncaught exception that propagates
     past a route handler (5xx-class).

  2. ``_safe_error()`` itself bumps to capture the soft-fail path —
     handler caught an exception internally and returned a sanitised
     200 with empty data. The middleware never sees these because the
     exception was swallowed.

Together: complete coverage of the "panel returns degraded data"
surface, bucketed by dashboard section.

The counter is process-local and resets on process restart — operator
wants "errors since last deploy", not "errors since beginning of time".
The dashboard surfaces this via a new ``/api/portal/handler-errors``
endpoint, polled by the ``bootHandlerErrors()`` widget on the Live page.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Iterable

# URL prefix → section name. Order matters: first prefix match wins, so
# place longer prefixes before shorter overlapping ones. The catch-all
# ``/api/portal/`` entry must come last so it only matches paths that
# none of the more specific prefixes claimed.
#
# The 11-section taxonomy mirrors the dashboard nav in
# ``src/sibyl/monitoring/static/portal/index.html:41-53``.
_SECTION_PREFIXES: list[tuple[str, str]] = [
    # Live page
    ("/api/portal/halts/", "live"),
    ("/api/portal/units/failed", "live"),
    ("/api/portal/incidents/", "live"),  # INC: Live's system health (Tomorrow reads it too)
    ("/api/portal/risk-gates", "live"),
    ("/api/portal/handler-errors", "live"),
    # Festina (two distinct prefix families)
    ("/api/portal/festina/", "festina"),
    ("/api/festina/", "festina"),
    # Per-page mappings
    ("/api/portal/strategies/", "strategies"),
    ("/api/portal/risk/", "risk"),
    ("/api/portal/models/", "models"),
    ("/api/portal/markets/", "markets"),
    ("/api/data-freshness", "markets"),
    ("/api/audit-trail", "audit"),
    ("/api/portal/chatops/", "chatops"),
    ("/api/portal/opportunities/", "sports"),
    ("/api/portal/alpha-funnel", "alpha-health"),
    ("/api/portal/grafana-embeds", "synthesis"),
    # Catch-all (must be LAST)
    ("/api/portal/", "other"),
]

# All known sections, derived from the prefix table. Used by the endpoint
# so the response shape is stable even when a section has zero errors.
KNOWN_SECTIONS: tuple[str, ...] = tuple(sorted({section for _, section in _SECTION_PREFIXES}))

# Per-bucket cap. Operator views the last hour, so 1000 timestamps per
# section is well over the realistic ceiling (one error/second sustained
# for 16 minutes). Trades old timestamps automatically via deque(maxlen).
_BUCKET_MAXLEN = 1000


def resolve_section(path: str) -> str:
    """Map a URL path to a dashboard section name.

    Returns ``"unknown"`` for paths that don't match any prefix —
    including the static asset routes (``/static/...``), the page
    routes (``/portal/...``, no /api/), and Prometheus' ``/metrics``.
    The endpoint filters these out by default so the widget shows
    only sections an operator can act on.
    """
    for prefix, section in _SECTION_PREFIXES:
        if path.startswith(prefix):
            return section
    return "unknown"


class HandlerErrorCounter:
    """Process-local handler-error rate tracker per dashboard section.

    Thread-safe via a single lock around the bucket dict. Counter resets
    on process restart — intentional, see module docstring.
    """

    def __init__(self, *, bucket_maxlen: int = _BUCKET_MAXLEN) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=bucket_maxlen))
        self._lock = threading.Lock()

    def bump(self, section: str) -> None:
        """Record one handler error in the named section.

        Cheap: O(1) deque append + lock acquire. The deque's maxlen
        bounds memory.
        """
        now = time.time()
        with self._lock:
            self._buckets[section].append(now)

    def errors_in_window(self, section: str, *, window_s: float = 3600.0) -> int:
        """Count errors in ``section`` newer than ``window_s`` seconds ago.

        Linear in bucket size (max ``bucket_maxlen``); fast enough for
        per-request endpoint calls. Doesn't mutate the bucket — old
        timestamps fall off naturally via the deque maxlen, not via
        cleanup-on-read.
        """
        cutoff = time.time() - window_s
        with self._lock:
            bucket = self._buckets.get(section)
            if not bucket:
                return 0
            # Iterate snapshot under the lock to avoid races with bump().
            return sum(1 for ts in bucket if ts >= cutoff)

    def snapshot(
        self,
        *,
        sections: Iterable[str] | None = None,
        windows: tuple[tuple[str, float], ...] = (
            ("errors_5m", 300.0),
            ("errors_1h", 3600.0),
        ),
    ) -> list[dict[str, object]]:
        """Build the JSON-shaped per-section list for the endpoint.

        Returns one entry per section with the requested rolling-window
        counts plus a colour bucket derived from the 1h count.

        Defaults to :data:`KNOWN_SECTIONS` (stable shape: every section
        appears even at zero) plus any extra sections that have been
        bumped (e.g. ``"unknown"`` if a path slipped past the prefix
        table). Caller can override via the ``sections`` argument.
        """
        if sections is None:
            with self._lock:
                seen = set(self._buckets.keys())
            sections = sorted(set(KNOWN_SECTIONS) | seen)

        out: list[dict[str, object]] = []
        for section in sections:
            row: dict[str, object] = {"section": section}
            errors_1h_for_color = 0
            for label, window_s in windows:
                count = self.errors_in_window(section, window_s=window_s)
                row[label] = count
                if label == "errors_1h":
                    errors_1h_for_color = count
            row["color"] = _color_for(errors_1h_for_color)
            out.append(row)
        return out


def _color_for(errors_1h: int) -> str:
    """Map a 1-hour error count to one of three operator colour states.

    Thresholds are arbitrary defaults that match the audit's
    "few/concerning/critical" mental model. Easy to tune later from
    operator feedback — the constants are local to this function.
    """
    if errors_1h >= 20:
        return "red"
    if errors_1h >= 5:
        return "yellow"
    return "green"


# Module-level singleton — both the ASGI middleware and the in-route
# ``_safe_error`` helper bump this same instance so the dashboard sees
# both classes of failures (uncaught + caught-and-swallowed).
_singleton: HandlerErrorCounter | None = None
_singleton_lock = threading.Lock()


def get_counter() -> HandlerErrorCounter:
    """Return the process-wide handler-error counter, lazily constructed.

    Late-binding the construction means `import sibyl.monitoring.handler_error_counter`
    has no side effects, which keeps test setup simple — each test that
    needs an isolated counter can construct its own ``HandlerErrorCounter()``.
    """
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                _singleton = HandlerErrorCounter()
    return _singleton
