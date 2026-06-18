# Wire a real Σ into Festina (activate covariance-aware sizing)

> **For agentic workers:** PR2 of covariance-aware sizing (PR1 = the allocator math, #991). Supply a real shrunk covariance Σ to `ConvictionAllocator.allocate(covariance=...)` from the candidate universe's returns, exposed via a `--covariance-lambda` CLI knob (default 0 = still dark). Gated on λ>0 (no fetch cost when off) and fail-safe (any fetch/data issue → Σ=None → blind allocation, unchanged behavior).

**Goal:** Make the covariance penalty *operable* — Σ flows from real returns and λ is an operator knob — without changing live behavior until λ>0 is set.

**Why:** PR1 shipped the math dark; it's inert without a Σ. This wires the data path so an operator can enable correlation-aware sizing (start on the paper book, tune λ, promote).

**Architecture:** New `festina/covariance.py` with a PURE core (`returns_to_covariance`) + an async I/O layer (`build_covariance`, fetches daily closes via `EquityPriceFetcher`, Ledoit-Wolf shrinkage). `festina_cli` gains `--covariance-lambda`; when >0 it builds Σ for the candidate tickers (keys of `scores`) and passes it to `allocate`. Σ is built at order-time (candidates known from the stored run) — no run-schema change.

---

### Task 1: `festina/covariance.py` — pure core

**File:** Create `src/sibyl/trading/festina/covariance.py`; test `tests/unit/trading/festina/test_covariance.py`

- [ ] `returns_to_covariance(aligned_closes: dict[str, list[float]], *, min_obs: int = 60) -> dict[str, dict[str, float]] | None`:
  - `tickers = sorted(aligned_closes)`. Caller guarantees equal-length, date-aligned close series.
  - Fail-safe `None` if: `< 2` tickers; series length `< min_obs + 1` (need min_obs returns); any non-finite close.
  - Build T×N close matrix → simple returns `r_t = c_t/c_{t-1} − 1` → (T-1)×N. If `< min_obs` rows → None.
  - `from sklearn.covariance import LedoitWolf`; `cov = LedoitWolf().fit(returns).covariance_` (N×N, PSD by construction).
  - Return `{ti: {tj: float(cov[i, j])}}`. (PSD + finite → passes the allocator's `_aligned_covariance` guard.)
- [ ] Tests: perfectly-correlated pair → off-diag ≈ var (positive); independent series → off-diag ≈ 0; `<min_obs` → None; single ticker → None; non-finite → None; output is symmetric + PSD (min eigenvalue ≥ −1e-8).

### Task 2: `build_covariance` — async I/O layer

**File:** same module; same test file (mock the fetcher)

- [ ] `async def build_covariance(tickers, *, fetcher, lookback_days: int = 180, min_obs: int = 60) -> dict | None`:
  - `end = datetime.now(UTC).date()`, `start = end − timedelta(days=lookback_days)`.
  - For each ticker: `df = await fetcher.fetch_daily(t, start, end)`; on exception or empty df → that ticker has no data. Build `{date: close}` from df's `date`/`close` columns.
  - Align on the INTERSECTION of dates across ALL tickers. If ANY ticker has no data, or the common-date count `< min_obs + 1` → return `None` (fail-safe — `_aligned_covariance` needs Σ covering every candidate anyway).
  - Build `aligned_closes` over the sorted common dates → `returns_to_covariance(...)`.
  - Wrap the whole thing so no exception escapes (→ None + warning): a covariance failure must never break order planning.
- [ ] Tests (mock fetcher): happy path → mapping covering all tickers; one ticker returns empty → None; fetcher raises → None; too few common dates → None.

### Task 3: wire into `festina_cli` (gated on λ>0, fail-safe)

**File:** `src/sibyl/cli/festina_cli.py` — the `plan_orders` command (~894) and the `festina-allocate` command (~488)

- [ ] Add CLI option `covariance_lambda: float = typer.Option(0.0, "--covariance-lambda", help="λ≥0 on the wᵀΣw name-correlation penalty; 0 = off (default). When >0, a Ledoit-Wolf Σ over the candidates' returns is fetched and applied; any fetch/data failure falls back to correlation-blind sizing.")`.
- [ ] In each command, after `scores` is built and before/at the `allocate` call:
  ```python
  covariance = None
  if covariance_lambda > 0:
      from sibyl.domains.equities.data.price_fetcher import EquityPriceFetcher
      from sibyl.trading.festina.covariance import build_covariance
      fetcher = EquityPriceFetcher()
      try:
          covariance = await build_covariance(list(scores), fetcher=fetcher)
      finally:
          await fetcher.close()
      if covariance is None:
          console.print("[yellow]covariance-lambda>0 but Σ unavailable — sizing correlation-blind[/]")
  config = AllocatorConfig(..., covariance_penalty_lambda=covariance_lambda)
  ... allocate(scores, sector_map=_SECTOR_MAP, covariance=covariance)
  ```
- [ ] λ=0 (default) → no fetch, no covariance, `AllocatorConfig.covariance_penalty_lambda=0` → byte-identical to today (the allocator is doubly-dark). Confirm the existing plan_orders tests still pass unchanged.

### Task 4: docs
- [ ] Plan note + a line in the allocator/Festina docs: enabling = set `--covariance-lambda` (start small, on the paper book; the allocator + Σ are PSD-guarded and fail-safe). Operator-tuned after a paper soak.

---

### After all tasks
- [ ] Heavy adversarial review (workflow). Lenses: (1) the pure `returns_to_covariance` is correct (returns math, Ledoit-Wolf, PSD/finite output) + its result passes the PR1 `_aligned_covariance` guard; (2) `build_covariance` is fail-safe on EVERY I/O path (fetch error, empty, partial, too-few-dates → None, never partial/raise); (3) DARK — λ=0 ⇒ no fetch + byte-identical allocation (prod unchanged; the fetch cost is paid only when enabled); (4) date alignment is correct (intersection; no look-ahead; returns aligned to closes); (5) no resource leak (fetcher.close in finally).
- [ ] `just pre-push`. PR + `just safe-merge`.

### Activation (operator, after merge — NOT in this PR)
Enable on the PAPER Festina first: set `--covariance-lambda` to a small value, run, compare the shadow book's risk/turnover vs blind, tune λ up gradually, then consider the live book. Same dark→validate→promote discipline. λ magnitude depends on the conviction-score vs variance scale — start tiny (e.g. 0.1–1.0) and watch the diversification effect.
