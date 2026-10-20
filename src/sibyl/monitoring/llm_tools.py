"""Tool implementations exposed to Ollama for ``/sibyl ask`` (Phase D).

Four read-only tools the local 70B model can call via Ollama function-calling:

* :func:`prom_query` — instant or range PromQL against Prometheus, with a
  whitelist that rejects label-mutating functions and non-``sibyl_*`` /
  non-``node_*`` queries.
* :func:`rag_search` — semantic search over the Sibyl RAG index built in
  ``src/sibyl/research/rag_index.py``.
* :func:`audit_trail_window` — read-only scan of the audit JSONL,
  optionally filtered by ``event_type``.
* :func:`list_active_strategies` — current strategies + armed status +
  day PnL aggregated from ``data/paper_*_state.json`` and the tournament
  leaderboard.

Design constraints (from `docs/research/grafana_slack_ops_design.md` §5):

* All tools are *read-only*; no state mutation. The Ollama model is the
  router, not the operator — the operator stays in the loop via the
  existing ``/sibyl halt|approve|reject`` actuating commands.
* Each tool returns a JSON-serializable dict / list-of-dicts so the
  caller can splice the result back into the chat as a ``tool`` message.
* The PromQL whitelist tries the dependency in ``[ops]`` extra
  (``prometheus_api_client``) for AST-style validation and falls back to
  a regex check when the dependency isn't installed.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


DEFAULT_PROM_URL = "http://localhost:9090"
PROM_QUERY_TIMEOUT_S = 5.0

# Functions that mutate labels — rejected by the whitelist because they
# could be used to forge cardinality or rename ``sibyl_*`` series into
# something the regex check would have caught.
_BANNED_FUNCTIONS = ("label_replace", "label_join", "drop_common_labels")

# Allowed metric-name prefixes. ``sibyl_*`` is the production family;
# ``node_*`` is required for node_exporter panels (Phase B infra dash).
_ALLOWED_PREFIXES = ("sibyl_", "node_")

# Pathological-cardinality heuristic: ``count(...{job=~".+"})`` without a
# more specific filter (e.g., a metric name + label predicate) tends to
# hammer Prometheus when the index is large.
_PATHOLOGICAL_CARDINALITY_RE = re.compile(r"\bcount\s*\(\s*\{\s*[^}]*job\s*=~\s*\".+\"[^}]*\}\s*\)")

# Bare metric-name extractor for the regex fallback when prometheus_api_client
# isn't available. Matches identifiers that look like Prom metric names —
# ``[a-zA-Z_:][a-zA-Z0-9_:]*`` — but only outside of string literals.
_METRIC_NAME_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_:]*)\s*(?:\{|\(|\[|@|$|\s|\))")
# Builtins we don't want to count as "metric names" when validating.
_PROM_BUILTINS = frozenset(
    {
        "rate",
        "irate",
        "increase",
        "sum",
        "avg",
        "min",
        "max",
        "count",
        "topk",
        "bottomk",
        "quantile",
        "histogram_quantile",
        "delta",
        "abs",
        "ceil",
        "floor",
        "exp",
        "ln",
        "log2",
        "log10",
        "round",
        "scalar",
        "vector",
        "time",
        "by",
        "on",
        "without",
        "ignoring",
        "group_left",
        "group_right",
        "and",
        "or",
        "unless",
        "bool",
        "offset",
        "le",
        "start",
        "end",
        "stddev",
        "stdvar",
        "predict_linear",
        "deriv",
        "clamp",
        "clamp_min",
        "clamp_max",
        "absent",
        "absent_over_time",
        "rate_over_time",
        "sum_over_time",
        "avg_over_time",
        "min_over_time",
        "max_over_time",
        "count_over_time",
        "quantile_over_time",
        "stddev_over_time",
        "stdvar_over_time",
    }
)


# ---------------------------------------------------------------------------
# PromQL whitelist
# ---------------------------------------------------------------------------


def _whitelist_promql(expr: str) -> str | None:
    """Return ``None`` if ``expr`` is allowed, else a human-readable reason.

    Tries the AST-style validation from ``prometheus_api_client`` first; on
    ImportError falls back to a regex pass that walks bare identifiers.
    """
    if not expr or not expr.strip():
        return "empty PromQL expression"

    text = expr.strip()

    # Banned functions — cheap substring check, identical for both paths.
    for bad in _BANNED_FUNCTIONS:
        if re.search(rf"\b{re.escape(bad)}\s*\(", text):
            return f"label-mutating function not allowed: {bad}"

    if _PATHOLOGICAL_CARDINALITY_RE.search(text):
        return "pathological cardinality: count() with bare job=~.+ filter"

    metrics = _extract_metric_names(text)
    if not metrics:
        return "no metric names found in expression"
    for name in metrics:
        if not name.startswith(_ALLOWED_PREFIXES):
            return f"metric not in sibyl_*/node_* namespace: {name}"
    return None


def _extract_metric_names(expr: str) -> list[str]:
    """Best-effort metric-name extraction.

    Tries ``prometheus_api_client.MetricsList``-style parsing if the package
    is installed; otherwise falls back to a regex over bare identifiers.
    The fallback rejects PromQL builtins (``rate``, ``sum``, ``by`` …) so
    they don't get mistaken for metric names.
    """
    try:
        # promql-parser is a transitive dep of prometheus_api_client; if
        # available, use it for a proper AST walk. Imported lazily so the
        # module loads cleanly without the [ops] extra installed.
        import promql_parser  # type: ignore[import-not-found]

        ast = promql_parser.parse(expr)
        names: list[str] = []
        _collect_metric_names_from_ast(ast, names)
        if names:
            return sorted(set(names))
    except Exception:  # noqa: BLE001 — fall back, never raise from validation
        pass

    return _regex_metric_names(expr)


def _collect_metric_names_from_ast(node: Any, out: list[str]) -> None:
    """Walk a promql_parser AST collecting VectorSelector metric names."""
    name = getattr(node, "name", None)
    if isinstance(name, str) and name and name not in _PROM_BUILTINS:
        out.append(name)
    for attr in ("expr", "lhs", "rhs", "params", "args"):
        child = getattr(node, attr, None)
        if child is None:
            continue
        if isinstance(child, list):
            for c in child:
                _collect_metric_names_from_ast(c, out)
        else:
            _collect_metric_names_from_ast(child, out)


def _regex_metric_names(expr: str) -> list[str]:
    """Regex fallback: extract candidate metric identifiers, drop builtins.

    The PromQL lexer surface we care about is small enough that a few
    targeted regex passes get the job done:

    1. Strip string literals so identifiers inside ``job="x"`` don't show up.
    2. Strip ``{...}`` label-selector blocks — every identifier inside is a
       *label* key, never a metric name.
    3. Strip ``by (...)`` / ``without (...)`` / ``on (...)`` / ``group_left (...)``
       grouping clauses — same reason.
    4. Strip ``[5m]`` / ``[1h]`` range vectors.
    5. The remaining identifiers are the metric names (plus a sprinkling
       of builtins which we filter out).
    """
    # 1. String literals.
    cleaned = re.sub(r'"[^"]*"', '""', expr)
    cleaned = re.sub(r"'[^']*'", "''", cleaned)
    # 2. Label-selector blocks. (Greedy across one block is fine — Prom
    # nests these only inside a metric name, never inside another block.)
    cleaned = re.sub(r"\{[^{}]*\}", "", cleaned)
    # 3. Grouping clauses with parens after a keyword.
    cleaned = re.sub(
        r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)",
        "",
        cleaned,
    )
    # 4. Range vectors / offsets like [5m], [1h], @1234567890.
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    cleaned = re.sub(r"@\s*[0-9.]+", "", cleaned)

    candidates = re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_:]*)", cleaned)
    out: list[str] = []
    for c in candidates:
        if c in _PROM_BUILTINS:
            continue
        if c in {"by", "on", "without", "ignoring", "group_left", "group_right"}:
            continue
        # Numeric-like (e.g., "1m" gets here because of \w+ — keep filtering)
        if c.isdigit():
            continue
        out.append(c)
    return sorted(set(out))


# ---------------------------------------------------------------------------
# Tool 1: prom_query
# ---------------------------------------------------------------------------


def prom_query(
    expr: str,
    range_minutes: int = 0,
    *,
    prom_url: str | None = None,
) -> dict[str, Any]:
    """Run instant or range PromQL query against Prometheus.

    Parameters
    ----------
    expr:
        PromQL expression. Must reference only ``sibyl_*`` or ``node_*``
        metrics; label-mutating functions are rejected.
    range_minutes:
        ``0`` → instant query (``/api/v1/query``); ``>0`` → range query
        over the last ``range_minutes`` minutes with a 30s step
        (``/api/v1/query_range``).
    prom_url:
        Override the Prometheus URL. Defaults to ``$SIBYL_PROMETHEUS_URL``
        or :data:`DEFAULT_PROM_URL`.

    Returns
    -------
    dict
        ``{"status": "success"|"error", "result_type": str|None,
        "result": list, "warning": str|None}``. On error, ``result`` is
        an empty list and the message lives in ``warning``.
    """
    reason = _whitelist_promql(expr)
    if reason is not None:
        return {
            "status": "error",
            "result_type": None,
            "result": [],
            "warning": f"rejected by whitelist: {reason}",
        }

    base = (prom_url or os.environ.get("SIBYL_PROMETHEUS_URL", DEFAULT_PROM_URL)).rstrip("/")

    try:
        import httpx  # local import keeps module importable without httpx
    except ImportError:
        return {
            "status": "error",
            "result_type": None,
            "result": [],
            "warning": "httpx not installed",
        }

    try:
        if range_minutes <= 0:
            url = f"{base}/api/v1/query"
            params = {"query": expr}
        else:
            import time

            end = int(time.time())
            start = end - int(range_minutes) * 60
            url = f"{base}/api/v1/query_range"
            params = {
                "query": expr,
                "start": str(start),
                "end": str(end),
                "step": "30s",
            }
        resp = httpx.get(url, params=params, timeout=PROM_QUERY_TIMEOUT_S)
        resp.raise_for_status()
        body = resp.json()
    except httpx.TimeoutException as exc:
        return {
            "status": "error",
            "result_type": None,
            "result": [],
            "warning": f"prometheus timeout: {exc}",
        }
    except httpx.HTTPError as exc:
        return {
            "status": "error",
            "result_type": None,
            "result": [],
            "warning": f"prometheus http error: {exc}",
        }
    except (ValueError, KeyError) as exc:
        return {
            "status": "error",
            "result_type": None,
            "result": [],
            "warning": f"prometheus malformed response: {exc}",
        }

    if (body or {}).get("status") != "success":
        err = (body or {}).get("error") or "prometheus error"
        return {
            "status": "error",
            "result_type": None,
            "result": [],
            "warning": str(err),
        }

    data = body.get("data") or {}
    return {
        "status": "success",
        "result_type": data.get("resultType"),
        "result": data.get("result", []),
        "warning": (body.get("warnings") or [None])[0],
    }


# ---------------------------------------------------------------------------
# Tool 2: rag_search
# ---------------------------------------------------------------------------


def _rag_index_path() -> Path:
    """Resolve the production RAG index pickle.

    Honors ``$SIBYL_RAG_INDEX_PATH`` first; otherwise probes the standard
    locations under the repo root.
    """
    env = os.environ.get("SIBYL_RAG_INDEX_PATH", "").strip()
    if env:
        return Path(env)
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "rag_index" / "v1.pkl"
        cur = cur.parent
    return Path.cwd() / "data" / "rag_index" / "v1.pkl"


# A hit's ``text`` goes verbatim into the /sibyl ask chat prompt. Since the
# index chunks long documents (2026-10-19) a hit can be a 100k-char commit or a
# 21k-char weekly letter that used to be skipped. Before that, an indexed doc
# had to fit nomic-embed-text's 2048 tokens; the longest such doc measured on
# 2026-10-19 (live Ollama 0.40.4) is commit 42d16dc6caad, 8,410 chars / 1,993
# tokens (next: 4959a33026bb, 8,183 / 1,970). 8,500 keeps both whole. It is a
# measured bound on that corpus, not a guarantee: a sparser doc can fit 2048
# tokens in more chars, and is then cut here with a marker.
RAG_HIT_MAX_CHARS = 8500


def _cap_hit_text(text: str) -> str:
    if len(text) <= RAG_HIT_MAX_CHARS:
        return text
    return (
        text[:RAG_HIT_MAX_CHARS]
        + f"\n[... truncated: first {RAG_HIT_MAX_CHARS} of {len(text)} chars shown]"
    )


def rag_search(query: str, k: int = 5) -> list[dict[str, Any]]:
    """Semantic search over Sibyl's RAG index.

    Parameters
    ----------
    query:
        Free-form text. Embedded by Ollama under the hood (via
        :class:`sibyl.research.rag_index.RAGIndex`).
    k:
        Maximum hits to return; the index ranks the full corpus and
        returns the top-k.

    Returns
    -------
    list of dict
        ``[{"id": str, "source_type": str, "text": str, "score": float},
        ...]``. ``text`` is capped at ``RAG_HIT_MAX_CHARS`` with a
        trailing ``[... truncated: ...]`` marker. Empty list when the
        index is missing or the query is empty — never raises.
    """
    if not query or not query.strip():
        return []

    try:
        from sibyl.research.rag_index import RAGIndex
    except Exception as exc:  # noqa: BLE001
        logger.warning("rag_search: import failed: %s", exc)
        return []

    path = _rag_index_path()
    if not path.is_file():
        logger.info("rag_search: index file missing at %s", path)
        return []

    try:
        idx = RAGIndex.load(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("rag_search: failed to load index %s: %s", path, exc)
        return []

    try:
        hits = idx.search(query, k=int(k))
    except Exception as exc:  # noqa: BLE001
        logger.warning("rag_search: search failed: %s", exc)
        return []

    out: list[dict[str, Any]] = []
    for score, doc in hits:
        out.append(
            {
                "id": doc.id,
                "source_type": doc.source_type,
                "text": _cap_hit_text(doc.text or ""),
                "score": float(score),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Tool 3: audit_trail_window
# ---------------------------------------------------------------------------


def _audit_files() -> list[Path]:
    """Return the candidate audit JSONL files we know about.

    Sibyl writes to two paths:

    * ``data/audit/trading_audit.jsonl`` — the primary AuditTrail singleton.
    * ``data/audit_trail.jsonl`` — the operator-override log used by the
      Slack handlers (Phase C).

    We scan both so ``audit_trail_window`` is a single source of truth for
    operator questions.
    """
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        root = Path(env)
        return [root / "audit" / "trading_audit.jsonl", root / "audit_trail.jsonl"]
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            data = cur.parent / "data"
            return [data / "audit" / "trading_audit.jsonl", data / "audit_trail.jsonl"]
        cur = cur.parent
    base = Path.cwd() / "data"
    return [base / "audit" / "trading_audit.jsonl", base / "audit_trail.jsonl"]


def _parse_iso(s: str) -> float | None:
    """Best-effort ISO-8601 → epoch seconds. Accepts both ``Z`` and offset."""
    from datetime import datetime

    if not s:
        return None
    text = s.strip()
    # Accept the trailing-Z UTC convention used by AuditTrail.
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except (ValueError, TypeError):
        return None


def audit_trail_window(
    start: str,
    end: str,
    event_type: str | None = None,
) -> list[dict[str, Any]]:
    """Read audit_trail rows in time window, optionally filtered by event_type.

    Parameters
    ----------
    start, end:
        ISO 8601 strings. Inclusive. Naive (no offset) values are
        interpreted as UTC.
    event_type:
        Optional. When supplied, only rows whose ``event_type`` field
        equals this value are returned.

    Returns
    -------
    list of dict
        Audit rows in chronological order. Malformed lines are skipped
        silently — the audit log is append-only, so a partial last line
        is normal.
    """
    t_start = _parse_iso(start)
    t_end = _parse_iso(end)
    if t_start is None or t_end is None or t_end < t_start:
        return []

    rows: list[tuple[float, dict[str, Any]]] = []
    for path in _audit_files():
        try:
            if not path.is_file():
                continue
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    ts_raw = row.get("ts") or row.get("timestamp")
                    if not isinstance(ts_raw, str):
                        continue
                    ts = _parse_iso(ts_raw)
                    if ts is None or ts < t_start or ts > t_end:
                        continue
                    if event_type and row.get("event_type") != event_type:
                        continue
                    rows.append((ts, row))
        except OSError as exc:
            logger.warning("audit_trail_window: read failed for %s: %s", path, exc)

    rows.sort(key=lambda pair: pair[0])
    return [r for _, r in rows]


# ---------------------------------------------------------------------------
# Tool 4: list_active_strategies
# ---------------------------------------------------------------------------


def _data_root() -> Path:
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env)
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data"
        cur = cur.parent
    return Path.cwd() / "data"


def _book_state(book: Any, data: Path) -> dict[str, Any] | None:
    """One book's state, read under the data root by the book's parser (B1)."""
    from sibyl.monitoring.books import LEDGER, OCAML

    if book.state_file is None:
        return None
    path = data / Path(book.state_file).relative_to("data")
    if not path.is_file():
        return None
    from sibyl.monitoring.ops_dashboard import DashboardDataReader, load_state_json

    # A file that exists and does not read raises (R1 fold-6): the caller's row says
    # "state unreadable", never "state file missing".
    if book.parser == LEDGER:
        return DashboardDataReader._parse_equities_value_ledger(path)
    if book.parser == OCAML:
        return DashboardDataReader._parse_ocaml_checkpoint(path)
    return load_state_json(path)


def _open_position_count(state: dict[str, Any]) -> int:
    """Count open positions in a paper-state dict.

    The schema varies a little by domain — older states have
    ``open_positions`` directly, newer states put a positions dict at
    ``positions`` keyed by ticker with ``quantity``.
    """
    direct = state.get("open_positions")
    if isinstance(direct, int):
        return int(direct)
    positions = state.get("positions") or {}
    if not isinstance(positions, dict):
        return 0
    # Each writer's shape (books.position_is_open): a PnLTracker {quantity}, the
    # market maker's {net_yes}, the copy trader's {token: shares}, and the Alpaca
    # snapshot's truncated fractional holding (quantity 0, market value kept).
    from sibyl.monitoring.books import position_is_open

    return sum(1 for p in positions.values() if position_is_open(p))


def _day_pnl_usd(state: dict[str, Any]) -> float | None:
    """Estimate today's PnL in USD from the paper-state snapshot.

    Prefer ``day_start_equity_cents`` + current equity = realized + cash
    + unrealized. Falls back to ``realized_pnl_cents`` when the day
    snapshot isn't present. None when the state carries no realized P&L (the
    OCaml DX checkpoint): unknown, never a substituted 0 (B1 fold).
    """
    if state.get("realized_pnl_cents") is None:
        return None
    try:
        cash = int(state.get("cash_cents") or 0)
        realized = int(state.get("realized_pnl_cents") or 0)
        unrealized = int(state.get("unrealized_pnl_cents") or 0)
        day_start = state.get("day_start_equity_cents")
        equity_now = cash + realized + unrealized
        if isinstance(day_start, (int, float)):
            delta_cents = equity_now - int(day_start)
            return delta_cents / 100.0
        return float(realized) / 100.0
    except (TypeError, ValueError):
        return 0.0


def list_active_strategies() -> list[dict[str, Any]]:
    """Current strategies + armed status + day PnL.

    Aggregates two sources:

    1. Every live book of the book table (``books.enumerate_books``, B1: the
       set the Strategies and Settings pages show), one row each, named by
       the book key. A book without state (NFL: no checkpoint configured) is
       listed with its ``state`` and no numbers, never silently absent;
       retired books are not listed.
    2. ``data/tournament/leaderboard_latest.json`` — variant rollup
       from :func:`sibyl.monitoring.tournament_leaderboard.compute_leaderboard`.
       Variants share the kill-switch namespace with strategies, so
       ``armed`` is checked against
       :func:`sibyl.monitoring.strategy_kill_switch.is_halted`.

    Returns
    -------
    list of dict
        ``[{"name": str, "domain": str, "armed": bool, "day_pnl_usd":
        float | None, "open_positions": int | None}, ...]``; a book row also
        carries ``venue``, ``challenger``, ``halt_note`` and, without state,
        ``state``. Never raises.
    """
    try:
        from sibyl.monitoring.strategy_kill_switch import is_halted
    except Exception:  # noqa: BLE001

        def is_halted(_name: str) -> bool:  # type: ignore[misc]
            return False

    data = _data_root()
    out: list[dict[str, Any]] = []

    # 1) The books (B1).
    from sibyl.monitoring.books import (
        DAILY_LOSS_CUTOUT_LABEL,
        NO_CHECKPOINT,
        NO_STATE_FILE,
        PORTAL_FILE_NOTE,
        STATE_UNREADABLE,
        book_latch,
        daily_loss_cutout,
        enumerate_books,
        kill_switch_status,
        own_latch,
    )

    for book in enumerate_books():
        try:
            state = _book_state(book, data)
            unreadable = False
        except Exception as exc:  # noqa: BLE001 — one book's file, never the tool
            logger.debug("list_active_strategies: %s %s (%s)", book.key, STATE_UNREADABLE, exc)
            state, unreadable = None, True
        portal_file = is_halted(book.strategy) or is_halted(book.key)
        row: dict[str, Any] = {
            "name": book.key,
            "domain": book.domain,
            "armed": None,
            "kill_switch_status": kill_switch_status(book, None),
            "halt_label": None,
            "portal_halt_file": portal_file,
            "portal_halt_note": PORTAL_FILE_NOTE if portal_file else None,
            "venue": book.venue,
            "challenger": book.challenger,
            "halt_note": book.halt_note,
        }
        # The latch read and the row's numbers sit inside the book's own boundary too
        # (fold-6 panel C2): a value ledger's LiveTrader checkpoint nested past the
        # decoder's depth, or a non-finite number the arithmetic cannot convert, is
        # this book's "state unreadable" row with an unknown latch, never a raise out
        # of the tool. Everything is computed first and added only when it all
        # converted, so a row never mixes a read latch with an unread state.
        try:
            # "armed" is the book's OWN kill switch, TRI-STATE like the Strategies page
            # (fold-2 MUST 5): None when the latch is unknown or the book has none
            # (kill_switch_status says which); a value ledger's is its LiveTrader's
            # checkpoint. The copy trader's daily-loss cutout also halts it, and says
            # so; its RiskManager latch is never checkpointed (K1 fold). The portal halt
            # file has no effect on any book (halt_note): present, never a halt (B1
            # fold).
            latch = own_latch(book, data, book_latch(book, state))
            cutout = daily_loss_cutout(state)
            fields: dict[str, Any] = {
                "armed": False if (latch or cutout) else (None if latch is None else True),
                "kill_switch_status": kill_switch_status(book, latch, cutout),
                "halt_label": DAILY_LOSS_CUTOUT_LABEL if cutout and not latch else None,
            }
            if state is None:
                fields.update(
                    {
                        "state": STATE_UNREADABLE
                        if unreadable
                        else NO_CHECKPOINT
                        if book.state_file is None
                        else NO_STATE_FILE,
                        "day_pnl_usd": None,
                        "open_positions": None,
                    }
                )
            else:
                fields.update(
                    {
                        "day_pnl_usd": _day_pnl_usd(state),
                        "open_positions": _open_position_count(state),
                    }
                )
        except Exception as exc:  # noqa: BLE001 — one book's files, never the tool
            logger.debug("list_active_strategies: %s %s (%r)", book.key, STATE_UNREADABLE, exc)
            fields = {"state": STATE_UNREADABLE, "day_pnl_usd": None, "open_positions": None}
        row.update(fields)
        out.append(row)

    # 2) Tournament leaderboard, if available.
    leaderboard = data / "tournament" / "leaderboard_latest.json"
    if leaderboard.is_file():
        try:
            payload = json.loads(leaderboard.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("list_active_strategies: leaderboard skip: %s", exc)
            payload = None
        if isinstance(payload, dict):
            variants = payload.get("variants") or payload
            if isinstance(variants, dict):
                for name, row in variants.items():
                    if not isinstance(row, dict):
                        continue
                    out.append(
                        {
                            "name": name,
                            "domain": str(row.get("domain") or ""),
                            "armed": not is_halted(name),
                            "day_pnl_usd": float(row.get("realized_7d_cents", 0) or 0) / 100.0,
                            "open_positions": int(row.get("n_filled", 0) or 0),
                        }
                    )

    return out


# ---------------------------------------------------------------------------
# Tool registry — used by the dispatcher in llm_nlq.py.
# ---------------------------------------------------------------------------


# JSON schema describing each tool the way Ollama's tool-calling API expects.
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "prom_query",
            "description": "Run instant or range PromQL query. Returns vector or matrix results.",
            "parameters": {
                "type": "object",
                "properties": {
                    "expr": {"type": "string"},
                    "range_minutes": {"type": "integer", "default": 0},
                },
                "required": ["expr"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rag_search",
            "description": "Semantic search over Sibyl's research/commits/audit corpus.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "k": {"type": "integer", "default": 5},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "audit_trail_window",
            "description": (
                "Read audit_trail rows in a time window, optionally filtered by event_type."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start": {"type": "string", "description": "ISO 8601 inclusive start"},
                    "end": {"type": "string", "description": "ISO 8601 inclusive end"},
                    "event_type": {"type": "string"},
                },
                "required": ["start", "end"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_active_strategies",
            "description": "Active strategies + armed status + day PnL.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


# Dispatch map used by llm_nlq.py.
TOOL_DISPATCH: dict[str, Any] = {
    "prom_query": prom_query,
    "rag_search": rag_search,
    "audit_trail_window": audit_trail_window,
    "list_active_strategies": list_active_strategies,
}
