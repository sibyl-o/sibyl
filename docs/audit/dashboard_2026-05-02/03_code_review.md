# Sibyl Dashboard Code Review — 2026-05-02

**Scope:** `portal_routes.py`, `ops_dashboard.py`, `dashboard_data_reader.py` (folded into `ops_dashboard.py`),
`LiveEventBus` (in `portal_routes.py`), `ChatActionsListener` (in `chat_ops/notify_listener.py`).
**Out of scope:** security (W2), data-flow tracing (W4).

---

## `src/sibyl/monitoring/portal_routes.py`

### HIGH severity

#### [HIGH] WebSocket subscriber unbounded growth on send failure
**File:Line:** `src/sibyl/monitoring/portal_routes.py:2722-2738`
**Issue:** `ws_live` calls `await sub.queue.get()` then `await websocket.send_json(event)`. If the client TCP buffer is full / slow, `send_json` blocks. While blocked, `LiveEventBus.publish()` keeps enqueueing into the same `sub.queue` (max=64). Once full, the `put_nowait()` in `publish()` raises `QueueFull` and the event is dropped — **but only for that subscriber**. Bus-side this is fine; receiver-side, the client only ever reads dropped data. There is no detection of "this client has been wedged for N seconds, kill it." A wedged TLS connection through Cloudflare Tunnel can therefore hold a queue + a coroutine indefinitely.
**Why it matters:** ten dashboard tabs left open after a network blip can each hold a wedged coroutine for the connection's full TCP keepalive window (Linux default 7,200s). Memory grows; Cloudflare-side tunnel slot is consumed. Not catastrophic, but operationally annoying after a Cloudflare flap.
**Suggested fix:** wrap the `send_json` in `asyncio.wait_for(..., timeout=10)`; on `TimeoutError` close the socket with code 1011 and let `finally` unsubscribe. Optionally track a per-subscriber "consecutive drops" counter in `LiveEventBus.publish` and force-close at, say, 64 sequential drops.

#### [HIGH] `LiveEventBus.publish` holds an asyncio.Lock across N subscriber sends
**File:Line:** `src/sibyl/monitoring/portal_routes.py:165-181`
**Issue:** `publish()` takes `self._lock`, then snapshots `subs = list(self._subs)` — releases lock implicitly after the `async with` block. Actually re-reading: the snapshot is taken inside the `async with self._lock:` block, then the for-loop runs **outside** the lock. Good. However, the snapshot itself happens under a lock that is held by every `subscribe()` and `unsubscribe()`. If `publish_sync` is called from a sync code path during heavy publish traffic, those new subscriptions queue up. Not a true deadlock, but the lock is unnecessary — `list(self._subs)` is already a copy, and the GIL serializes append/remove. The `asyncio.Lock` adds ~10µs overhead per publish for no correctness benefit on CPython.
**Why it matters:** under load (every kill-switch flip + every chat-action LISTEN notify is a publish), every publish takes the lock. If any subscriber's `unsubscribe` is awaiting the lock, publish has to wait too. Real cost is small but the guard is misleading.
**Suggested fix:** drop the lock entirely — Python list `.append()` and `.remove()` are GIL-atomic. Or use a `set` and document the lock-free invariant.

#### [HIGH] `_start_anomaly_subscriber` uses `@app.on_event("startup")` (deprecated, will silently no-op in FastAPI > 0.110)
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:2441, 2475, 2501, 2532`
**Issue:** four `@app.on_event("startup"|"shutdown")` decorators. `on_event` is deprecated since FastAPI 0.93 and will be removed. Once the project's FastAPI pin floats past the removal point, these handlers will silently not run — meaning `ChatActionsListener` and `AnomalyToTicketSubscriber` won't start, the cross-process LISTEN/NOTIFY plumbing dies, and the browser falls back to 30s polling **with no warning**.
**Why it matters:** silent feature regression on dependency upgrade. The chatops dashboard is the operator's primary signal that an approval went through; loss of LISTEN means a 30s lag where the operator may double-approve.
**Suggested fix:** migrate to the lifespan context manager:
```python
from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app):
    # startup: ChatActionsListener, AnomalyToTicketSubscriber
    yield
    # shutdown: stop both

app = FastAPI(..., lifespan=lifespan)
```

### MEDIUM severity

#### [MEDIUM] `read_audit_trail` does `fh.readlines()[-50_000:]` — full-file read into memory
**File:Line:** `src/sibyl/monitoring/portal_routes.py:294-298`
**Issue:** the comment says "bounded to 50k lines" but `fh.readlines()` reads the **entire file** into memory and *then* slices. `data/audit/trading_audit.jsonl` grows monotonically (append-only). After 6 months at the rate the AuditTrail logs (every risk check, every fill, every override), this file can be hundreds of MB; the dashboard reads the whole thing on every `/api/audit-trail` call (no caching either — unlike the JSONL trade-log reader which uses `_cached_read`).
**Why it matters:** dashboard latency degrades with audit-log size. The risk-gates endpoint at line 1380 calls this with `limit=2000` on every page render; multiply by 10 dashboard tabs polling. RSS spikes per request. The implemented `_tail_jsonl` in `ops_dashboard.py:427` already has the right pattern (seek-from-end for files > 1 MB) — `read_audit_trail` should reuse it.
**Suggested fix:** factor `_tail_jsonl` out of `DashboardDataReader` (or re-implement) and use it here. Cap the disk read at ~5 MB regardless of file size; 5 MB of newline-delimited JSON yields >> 50k entries.

#### [MEDIUM] `api_portal_festina_details` shells out to `sibyl festina weights` on every request
**File:Line:** `src/sibyl/monitoring/portal_routes.py:2081-2123`
**Issue:** the endpoint forks a subprocess (`subprocess.check_output`) **synchronously inside an async route handler**. `subprocess.check_output` blocks the event loop while the subprocess starts (`uv` venv + import-light Typer CLI startup is ~300-800 ms). This happens on every page render of the Festina dashboard tab.
**Why it matters:** (1) blocks the FastAPI event loop for ~500 ms per request — every other endpoint stalls. (2) Hardcodes path `project_root / ".venv" / "bin" / "sibyl"` which fails in any deploy that uses a different venv layout (and on gmk where the venv lives at `/home/sibyl/sibyl/.venv` matching this — but on Mac dev where no `.venv` exists at the project root, the fallback raises FileNotFoundError caught by the broad `except Exception`, silently returning empty `configured_weights`). Operator sees an empty weights table and has no idea why.
**Suggested fix:** parse the FestinaConfig directly via Python import (the CLI is just calling FestinaConfig methods anyway). Or cache the parsed weights for 5 minutes — config rarely changes. If shelling out must stay, use `asyncio.create_subprocess_exec` like `api_options_status` does.

#### [MEDIUM] Worklist endpoint sorts list three times back-to-back
**File:Line:** `src/sibyl/monitoring/portal_routes.py:2317-2347`
**Issue:** `items.sort` is called three times. Comment correctly admits the first sort is wrong and is fixed by the second + third. The intent is "stable sort by ts then by severity to get severity-major + ts-descending within band." That's two sorts, not three; the first call is dead code that the second + third overwrite. Furthermore, the first sort's lambda has dead code in the comment block referencing a "reverse-string trick" that doesn't actually do anything.
**Why it matters:** confusing sort logic that took three passes to get right, with the abandoned attempt left in. Future readers will assume the first sort is load-bearing and try to "fix" it.
**Suggested fix:** delete the first `items.sort(...)` block entirely; the trailing two sorts compose to give the correct stable order. Add a one-line comment: "sort ts-desc first, then sev-desc — Python sort is stable so within a sev band rows stay ts-descending."

#### [MEDIUM] `api_chatops_routine_log` reads up to 50k lines from each candidate file
**File:Line:** `src/sibyl/monitoring/portal_routes.py:1832-1834`
**Issue:** for every candidate log file inside the time window, `f.read_text(...).splitlines()[-50_000:]` reads the whole file. Files older than the 24h cutoff are skipped via mtime gate, fine — but a single 500 MB log file inside the window is read fully. The cutoff/filter then iterates the file in reverse — but the I/O has already happened.
**Why it matters:** an `11-research-digest` routine that grows a 200 MB log over a busy week causes a 200 MB read on every dashboard tab refresh that hits this endpoint.
**Suggested fix:** mirror the seek-from-end pattern in `_tail_jsonl` — read the last ~5 MB of each file, decode, splitlines, drop the partial first line.

#### [MEDIUM] Chatops endpoints construct `ChatActions()` per request
**File:Line:** `src/sibyl/monitoring/portal_routes.py:1555, 1603, 1738`, plus `RecommendationQueue()` similarly at 1178, 1738, 2203
**Issue:** every chatops/recommendation read or write builds a fresh `ChatActions()` (and downstream a fresh PG pool reference). Combined with FastAPI's per-request handler, multiplied by polling (every 30s from each open tab), this is a steady stream of object construction. Also makes test-time mocking awkward — there's no DI seam.
**Why it matters:** PG pool is shared (5 conns max per `src/sibyl/db.py`), so connection pressure is bounded. But: (1) testing-friendliness drift, you can't mock `ChatActions` for these endpoints without monkey-patching the import; (2) per-request object construction is wasteful; (3) violates the pure-planner / impure-CLI pattern documented in MEMORY.
**Suggested fix:** instantiate `ChatActions`, `RecommendationQueue`, `LessonsStore` once in `build_router`, close over them in the route closures. For tests, accept overrides via `build_router(*, project_root, chat_actions=None, rec_queue=None, ...)`.

### LOW severity

#### [LOW] Dead-ish parameter in `_workspace_fallback_save`
**File:Line:** `src/sibyl/monitoring/portal_routes.py:358-366`
**Issue:** atomic-rename is correctly implemented, but `tmp.write_text(...)` doesn't `fsync`. Loses last-saved workspace on a hard reboot mid-write. Probably acceptable for ad-hoc UI workspaces.
**Suggested fix:** noted but probably skip — operator can re-save.

#### [LOW] `_safe_source_name` returns bool; one caller treats it as a guard, all others assume truthy = safe
**File:Line:** `src/sibyl/monitoring/portal_routes.py:715-719`
**Issue:** function name reads like "return the safe form" but returns `bool`. Misleading. Also the body `c.isalnum() or c in ("_", "-")` allows `--` which is not a path-traversal vector but is a flag-injection vector if any code ever shells out with `source` as an argv element.
**Suggested fix:** rename to `_is_safe_source_name`. Reject leading `-` to defang flag-injection.

#### [LOW] `read_audit_trail` filter for `start`/`end` does string lexicographic compare on ISO timestamps
**File:Line:** `src/sibyl/monitoring/portal_routes.py:315-318`
**Issue:** lexicographic compare works ONLY when both sides are valid ISO-8601 UTC strings of the same length and format. If the audit trail ever shifts to use offsets (`+00:00` vs `Z`) or sub-second precision varies, the compare silently misclassifies. The endpoint takes `start: str | None` straight from the user with no validation.
**Suggested fix:** parse both sides as datetimes; compare datetimes. Document the contract.

#### [LOW] `_widget_render_histogram` uses private `REGISTRY._names_to_collectors`
**File:Line:** `src/sibyl/monitoring/portal_routes.py:560-580`
**Issue:** reaches into the private `_names_to_collectors` dict of `prometheus_client.REGISTRY`. Acknowledged in the comment. Future prometheus_client release breaks this silently — lazy build re-registers, hits `ValueError: Duplicated timeseries`, exception caught, `_WIDGET_RENDER_HIST` stays None forever, observations silently drop.
**Suggested fix:** wrap registration in a module-level `try/except ValueError: pass` once at import time, store the histogram in a global. Or use `Histogram(..., registry=None)` and explicitly attach.

#### [LOW] `_detached_widget_shell` constructs HTML via string concatenation
**File:Line:** `src/sibyl/monitoring/portal_routes.py:588-626`
**Issue:** sanitizes `widget_id` to alnum + `-_.`, then drops it into HTML. Safe given the sanitizer, but the same template would be 10 lines of `jinja2` and obviously safe. Existing `static/portal/index.html` is also built this way (see `_read_index_html`). Cluster-level pattern — would benefit from a single Jinja2 template loader.
**Suggested fix:** consolidate detached + index HTML behind a tiny Jinja2 helper.

#### [LOW] WebSocket "hello" greeting hardcodes timestamp format
**File:Line:** `src/sibyl/monitoring/portal_routes.py:2727-2729`
**Issue:** `datetime.now(UTC).isoformat(timespec="milliseconds")` is also used in `LiveEventBus.publish` (line 173). Same pattern duplicated. Trivial.
**Suggested fix:** factor into `_iso_now()` module-level helper.

---

## `src/sibyl/monitoring/ops_dashboard.py`

### HIGH severity

#### [HIGH] `_cached_read` returns *mutable* cached objects — callers can corrupt the cache
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:121-149`
**Issue:** the cache stores parsed dicts/lists. Every reader (`read_paper_states`, `read_model_registry`, `read_status`) returns these directly. Some callers mutate them — e.g. `_inject_state_extras` (line 207-221) writes to `parsed["state_age_s"]`, `parsed["kill_switch_active"]`. `read_paper_states` calls `_inject_state_extras(parsed, f)` after `_cached_read` returns — meaning the **cached** dict is being mutated. On the next cache hit (within `cache_ttl_s=2.0`), `state_age_s` from the previous read is stale; `_inject_state_extras` overwrites it, fine. But: `read_status` then reads `s.get("kill_switch_active")` — and `read_trading` (line 1901) does `s["model_status"] = status` — directly mutating the cached object.
**Why it matters:** within the 2s TTL window, the cached dict accumulates fields from prior readers. If the file is then read by a different reader path that doesn't expect `model_status` to exist (e.g. a JSON serializer somewhere), it now sees alien fields. More critically: parallel requests racing the same cache entry can interleave mutations. CPython GIL prevents partial writes but doesn't prevent stale-read-before-write conditions.
**Suggested fix:** either deep-copy on cache return (`copy.deepcopy(cached_data)` — fine for these <100 KB JSONs) or treat cached entries as immutable and never mutate. The latter is more invasive.

#### [HIGH] `read_paper_states` mutates cached dict via `_inject_state_extras` after `_cached_read`
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:171-205`
**Issue:** related to the above but specific. `parsed = self._cached_read(...)` returns the cached dict; then `parsed["domain"] = ...`, `parsed["label"] = ...`, `parsed["file"] = ...` — these are write-through to the cache. On the second call within 2s, the cache still has those fields — but `cache_key=f"paper:{filename}"` includes the filename, so each domain has its own cache entry; since the same file is parsed once and re-tagged with the same domain/label/file, the mutation is idempotent. **HOWEVER**, `read_trading` then tags `s["model_status"] = status` (ops_dashboard.py:1905) on items returned from `read_paper_states()`. Next call to `read_paper_states()` returns a list with the alien `model_status` field still set from the previous request.
**Why it matters:** `model_status` leaking into other readers' return shapes. `read_status` and `read_risk_state` both call `read_paper_states()` and could see the contaminated dict. Probably not user-visible because the JSON serializer just emits the extra field, but it's a footgun.
**Suggested fix:** as above — copy on read or treat cached as immutable. Or `read_paper_states` returns a fresh list of fresh dicts each call.

#### [HIGH] `_compute_metrics` Sortino returns `float('inf')` for an upward-only series
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:1346-1352, 1369-1373`
**Issue:** when `downside` is empty (no negative returns), Sortino is set to `float('inf') if mean_r > 0 else None`. Then the rounding line: `round(sortino, 3) if sortino is not None and sortino != float("inf") else sortino`. This returns the literal `float('inf')` to the caller. JSON serialization of `float('inf')` raises `ValueError: Out of range float values are not JSON compliant` in standard `json.dumps` with `allow_nan=False` — but FastAPI's default JSON response uses `json` with `allow_nan=True` so it serializes as `Infinity` (invalid JSON per RFC 8259, breaks `JSON.parse` in browsers).
**Why it matters:** any paper book with a flawless upward equity curve emits invalid JSON. The dashboard's frontend `JSON.parse` will throw → entire `/api/trading` payload fails to render. Easy to repro: a freshly-funded paper book with one or two profitable trades and no losses.
**Suggested fix:** return a sentinel (`None` or a large finite number like `999.0`) instead of `inf`. Document that "no downside observations" is the cause.

### MEDIUM severity

#### [MEDIUM] `read_data_freshness` calls `p.stat()` twice per source
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:1267-1275`
**Issue:** `age_s = time.time() - p.stat().st_mtime` then `entry["last_updated"] = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat()`. Two `stat` syscalls per file × ~30 files = 60 syscalls per call. Cheap but pointless.
**Suggested fix:** `mtime = p.stat().st_mtime; age_s = time.time() - mtime; ...`

#### [MEDIUM] `read_trade_log` cache key includes `scan_limit`
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:411-414`
**Issue:** `cache_key=f"trades:{jsonl}:{scan_limit}"`. Scan_limit is computed from `limit` and `include_snapshots`. So `read_trade_log(limit=200, include_snapshots=False)` and `read_trade_log(limit=50, include_snapshots=False)` get different cache keys (scan_limits 1000 and 500 respectively) and re-read the file. Same data, two cache entries. Cache grows by call-shape.
**Why it matters:** unbounded cache growth as endpoints with varying limits poll. Each entry is a parsed JSONL list — not tiny.
**Suggested fix:** key on `jsonl` only, store the maximum-scanned-so-far list, slice in memory for smaller asks.

#### [MEDIUM] Unbounded glob in `read_paper_states`
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:163`
**Issue:** `data_dir.glob("paper_state_*.json")` returns all matches sorted. No upper bound. If the data dir accumulates many old paper-state checkpoints (versioned), every dashboard refresh iterates the whole directory.
**Why it matters:** filesystem op + parse-and-cache for each file. Operator was `paper_state_v1.json` through `v15` at one point; now all deprecated but if any are left lying around they get parsed every refresh.
**Suggested fix:** filter by registry's `deprecated` set before parsing.

#### [MEDIUM] `api_db_health` cache lifecycle is not thread-safe
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:2042-2094`
**Issue:** uses `nonlocal _db_health_ts` and a closure-captured `_db_health_cache: dict`. Two concurrent requests racing: both see TTL expired, both call `pool_stats()`, both `dict.clear() + update()`. CPython GIL prevents corruption mid-update, but you can get a partially-populated cache (e.g. one request finished `system` but not `nfl`; the other clobbers with its own partial). Not a critical bug but confusing.
**Suggested fix:** use an `asyncio.Lock` around the cache-recompute path.

#### [MEDIUM] `_BearerAuthMiddleware` permits `/api/status` without auth via `PUBLIC` role
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:1696-1697` + middleware at 1544-1573
**Issue:** the middleware's `_AUTH_EXEMPT_PATHS` is `{"/health", "/metrics", "/", "/index.html"}`. `/api/status` is NOT in the exempt list, so every request to it must carry a Bearer token. But the route is decorated `_role: Role = require_role(Role.PUBLIC)` — meaning the **role check** allows anonymous, while the **bearer check** still requires a token. A drift: comment says "PUBLIC: /health (above), /api/status" but the middleware will 401 on `/api/status` if no token.
**Why it matters:** apparent but not real bug — depends on whether the bearer token is "system auth" or "operator identity." If the operator strips the bearer token to test a public surface (`curl /api/status`), they get 401 not 200. Comment is misleading.
**Suggested fix:** either add `/api/status` to `_AUTH_EXEMPT_PATHS` (matches the documented intent) or update the docstring/comment.

### LOW severity

#### [LOW] `_DATA_SOURCES` hardcodes `AAPL.parquet` as the canonical staleness probe
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:58-79`
**Issue:** all per-ticker UW/FMP staleness signals key off `AAPL.parquet`. If AAPL is removed from the ingestion universe (re-screening) the entire UW/FMP freshness panel goes red even though all 444 other tickers are fresh.
**Suggested fix:** probe the freshest mtime in each directory, not a single file.

#### [LOW] `_parse_paper_state` divides by `trade_count` — guards against zero, good. But `total_pnl_pct` divides by `initial`
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:262`
**Issue:** `(total_pnl_cents / initial * 100) if initial else 0.0` — uses bare truthiness; negative initial (impossible but) returns `0.0`. Trivial; flag for cluster pattern.

#### [LOW] `read_process_health` checks `Path(f"/proc/{pid}").is_dir()`
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:1083`
**Issue:** Linux-only. On Mac dev (operator's primary editor), `/proc` doesn't exist; PID liveness check always returns False, even though the dashboard correctly falls back to "state file modified within 120s = likely alive." The fallback masks the real bug — dashboard shipping non-portable code without comment.
**Suggested fix:** add `import sys; if sys.platform != "linux"` guard with explicit comment, OR use `psutil.pid_exists(pid)` for cross-platform.

#### [LOW] `read_settlements` parses with `datetime.fromisoformat(settle_str)` then `replace(tzinfo=UTC)` if naive
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:1024-1028`
**Issue:** `fromisoformat` accepts most ISO-8601 in Python 3.11+, but treats a date-only string ("2026-05-02") as a naive midnight. Subsequent `.replace(tzinfo=UTC)` then computes `days_until` from UTC midnight, which can be off by up to a day depending on the contract's actual settlement timezone. Probably acceptable.

#### [LOW] Endpoint docstrings in `ops_dashboard.py` are inconsistent
**File:Line:** various `@app.get` decorators throughout
**Issue:** some endpoints have multi-paragraph docstrings explaining intent and rationale (e.g. `api_strategies` at line 1700), others have a one-liner (`api_models`), several have none (`api_trading`, `api_risk`). Cluster-level style drift.
**Suggested fix:** establish a one-paragraph minimum docstring template per endpoint; move the long context into the module docstring.

---

## `src/sibyl/chat_ops/notify_listener.py`

### HIGH severity

#### [HIGH] `_run` reconnect loop doesn't bound failure attempts
**File:Line:** `src/sibyl/chat_ops/notify_listener.py:152-178`
**Issue:** infinite reconnect loop with exponential backoff capped at 30s. If PG is permanently down (e.g. wrong creds after a rotation), the listener thread spins forever logging warnings. Acceptable for a daemon, but no metric is emitted — there's no way for the dashboard or Prometheus to know "the LISTEN feed has been broken for 6 hours."
**Why it matters:** operator's "real-time" dashboard silently degrades to 30s polling. The only signal is a warning in logs.
**Suggested fix:** emit a Prometheus counter `sibyl_chat_listener_reconnect_failures_total` and a gauge `sibyl_chat_listener_pg_available`. The /metrics scrape will surface it.

### MEDIUM severity

#### [MEDIUM] `_open_connection` doesn't time out the `cur.execute("LISTEN ...")` call
**File:Line:** `src/sibyl/chat_ops/notify_listener.py:131-150`
**Issue:** `connect_timeout=10` is set in the DSN, good — but once the connection succeeds, `LISTEN` itself has no application-level timeout. If PG is reachable but the channel is contended (e.g. an exclusive lock blocks LISTEN registration), the listener thread hangs without indicating progress.
**Suggested fix:** wrap `cur.execute("LISTEN ...")` in a `statement_timeout` SET, or document that LISTEN is essentially instant in practice and skip.

#### [MEDIUM] `_dispatch` uses `loop.call_soon_threadsafe` without checking `loop.is_closed()`
**File:Line:** `src/sibyl/chat_ops/notify_listener.py:217-223`
**Issue:** if the FastAPI loop has been closed (e.g. during shutdown) but the listener thread's `_stop_event` hasn't been set yet (race), `call_soon_threadsafe` raises `RuntimeError: Event loop is closed`. Caught by the broad `except Exception`, logs a warning. Survives, but the comment "Loop may have been closed" hints this is a known concern that's papered over.
**Why it matters:** spurious log noise during normal shutdown. Not data loss.
**Suggested fix:** check `if self._loop is not None and not self._loop.is_closed()` before scheduling.

### LOW severity

#### [LOW] Module-level `_sleep` is exposed for monkey-patching but never called
**File:Line:** `src/sibyl/chat_ops/notify_listener.py:255-257`
**Issue:** docstring says "exposed for monkey-patching" but no caller in the module uses `_sleep` — the loop uses `self._stop_event.wait(timeout=backoff)`. Dead code.
**Suggested fix:** delete.

#### [LOW] `set_listener` and `get_listener` global pattern duplicates the LiveEventBus singleton pattern
**File:Line:** `src/sibyl/chat_ops/notify_listener.py:232-251`
**Issue:** same module-singleton-with-reset pattern as `LiveEventBus._BUS` in `portal_routes.py`. Two different singleton implementations. Cluster-pattern.
**Suggested fix:** factor into a tiny `Singleton` helper or just live with the duplication.

---

## `src/sibyl/monitoring/strategy_kill_switch.py` (touched by panel-flagged file race concern)

### HIGH severity

#### [HIGH] `clear_halt` writes paper-state via temp+rename but READ is non-atomic vs concurrent writers
**File:Line:** `src/sibyl/monitoring/strategy_kill_switch.py:178-193`
**Issue:** `clear_halt` does `state = json.loads(paper_state_path.read_text())` then `tmp.write_text + tmp.replace`. The rename is atomic; the read is not. If a paper-trader process is concurrently writing `paper_<domain>_state.json` via the same temp+rename pattern, the read can land on a partially-replaced view — actually `tmp.replace` is atomic at the syscall level (POSIX `rename(2)`), so the read sees either the old or new file in full, NOT a partial view. Good.
**However:** the read+modify+write sequence is **not atomic at the application level**. Sequence: dashboard reads state vN; trader writes state vN+1; dashboard writes (vN with kill_switch=False) → trader's vN+1 lost.
**Why it matters:** the trader's latest position counters / equity / kill-switch state can be silently rolled back by the dashboard's "clear halt" mutation. Specifically the trader updating equity_cents at the same moment the operator clicks "clear halt" → equity_cents reverts to vN's value; trader's next refresh will overwrite again with current equity. So the visible damage window is one trader-cycle. Still a race.
**Suggested fix:** require advisory file locking (`fcntl.flock`) on the read+write sequence. Or move kill-switch state out of paper_state.json into a dedicated `data/kill_switches/<domain>.state.json` file owned only by the kill-switch module.

---

## Cross-file patterns worth promoting

### Good pattern: explicit "missing" / "stale" / "fresh" / "corrupt" status enums
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:2249-2279` (api_portfolio_greeks)
This endpoint returns a status string instead of zero-filling on error. Comment is explicit about why ("zero-fill looked identical to a flat book"). This pattern should be replicated in `read_data_freshness`, `read_ipc_status`, and any other reader where "no data" and "zero data" are operationally distinct. The pattern aligns with the broader "explicit None over fabricated zeros" principle in `decision_support.py`.

### Good pattern: `HaltContext` + single source of truth
**File:Line:** `src/sibyl/monitoring/ops_dashboard.py:728-811` (read_risk_state)
Documented that pre-2026-05-02 this method duplicated halt-discovery logic; now delegates to `decision_support.list_active_halts`. The "single source of truth" refactor is exactly the right pattern. Several other endpoints (`/api/strategies` at 1729, `/api/portal/halts/active` at 1421) consume the same `list_active_halts` — this is excellent.

### Good pattern: soft-fail on data-source unavailability
Most read endpoints catch broad `Exception` → return `{error: ..., <empty fields>}`. The dashboard never 500s. This is correct for an ops surface that must stay green during partial outages. The trade-off (silent failures hiding bugs) is mitigated by the `logger.exception` calls preserving stack traces in journald.

### Anti-pattern: lazy / per-request imports in hot paths
Almost every endpoint does `from sibyl.X import Y` inside the handler. Some justification (avoiding circular imports), but most are pure laziness. Cold-start cost per handler. A first-render of the Festina dashboard fires ~8 imports.
**Recommendation:** move imports that are not optional dependencies to module top.

---

## Code health summary

**Maintainability — moderate.** `portal_routes.py` and `ops_dashboard.py` are both ~2700 lines with 40+ endpoints each. Many endpoints are 50-100+ lines (e.g. `api_strategies` at 184 lines, `api_portal_festina_details` at 234 lines, `api_portal_worklist` at 204 lines). The pattern of "construct-stores-per-request, do five separate try/except blocks, soft-fail to empty data" is consistent and easy to read in isolation, but the repetition across 80+ handlers is a cluster-level bloat. A middle layer of injected, cached service objects (`ChatActions`, `RecommendationQueue`, `LessonsStore`, `FestinaRunRepository`) would cut roughly 30% of the line count and make every endpoint testable without monkey-patching imports. The HaltContext + decision_support refactor pattern is the right model — apply it to chatops, festina, lessons.

**Hot spots prioritized:** (1) `_compute_metrics` returning `float('inf')` is a real production bug — fix first, low-effort, high-impact. (2) Replace deprecated `@app.on_event` with `lifespan` before the next FastAPI bump — silent feature regression risk. (3) `_cached_read` mutable-cache bug needs either deep-copy-on-return or an immutability convention. (4) Audit-trail full-file `readlines()` should reuse the seek-from-end `_tail_jsonl` pattern. (5) `api_portal_festina_details` shelling out synchronously inside an async handler.

**Patterns worth replicating:** the explicit-status-enum pattern in `api_portfolio_greeks` (`missing`/`stale`/`fresh`/`corrupt`), the single-source-of-truth halt enumeration via `list_active_halts`, the soft-fail-with-`logger.exception` contract for read endpoints, and the "configured priors with cadence label" pattern in `read_data_freshness` (operator can tell at a glance if a "stale" warning is real-stale or just past-cadence). These three patterns alone account for most of the dashboard's recovered usability after the 04-30 rebuild and should be promoted as the de facto contract for any new `/api/*` endpoint.
