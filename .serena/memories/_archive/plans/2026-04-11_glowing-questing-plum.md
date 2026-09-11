# Fix All CI Errors (31 issues, 10 files)

## Context

CI has 10 test failures, 13 test errors, 21 lint errors. All from code added in other sessions. Fix locally, test, commit, push once to minimize GH compute.

---

## Source Fixes (3 bugs)

### Fix 1: VaR off-by-one
**File:** `src/sibyl/monitoring/risk_analytics.py:167-168`
```
OLD: idx_5 = min(max(0, int(n * 0.05)), n - 1)
     idx_1 = min(max(0, int(n * 0.01)), n - 1)
NEW: idx_5 = max(0, int((n - 1) * 0.05))
     idx_1 = max(0, int((n - 1) * 0.01))
```
Per Gemini: `int((n-1) * p)` is safer for small n than `int(n*p) - 1`.

### Fix 2: estimates_fetcher revision_breadth default
**File:** `src/sibyl/domains/equities/data/estimates_fetcher.py:142`
```
OLD: "revision_breadth": NAN,
NEW: "revision_breadth": 0,
```

### Fix 3: Unused import
**File:** `src/sibyl/domains/equities/data/uw_insider_fetcher.py:19`
```
OLD: from collections import defaultdict
NEW: (delete line)
```

---

## Lint Fixes (E501 — 6 lines too long)

### Fix 4: ingestion.py lines 1596, 1625, 1654, 1683 (identical pattern x4)
Each instance:
```
OLD:                     df = pd.DataFrame([{"date": pd.Timestamp.now().strftime("%Y-%m-%d"), **signals}])
NEW:                     today = pd.Timestamp.now().strftime("%Y-%m-%d")
                         df = pd.DataFrame([{"date": today, **signals}])
```

### Fix 5: model.py:116
```
OLD:             model_type = self._metadata.get("model_type", "xgboost") if self._metadata else "xgboost"
NEW:             model_type = (
                     self._metadata.get("model_type", "xgboost")
                     if self._metadata
                     else "xgboost"
                 )
```

### Fix 6: trainer.py:214
```
OLD:             date_level = feature_df.index.get_level_values("date") if "date" in feature_df.index.names else None
NEW:             date_level = (
                     feature_df.index.get_level_values("date")
                     if "date" in feature_df.index.names
                     else None
                 )
```

---

## Test Fixes (7 test files)

### Fix 7: test_webhooks.py — change all http:// to https://
Lines to change: 41, 149, 191, 215, 287, 349
All `http://` → `https://` (tests mock HTTP client, never makes real requests)

### Fix 8: test_options_divergence.py:211 — mock wrong method
```
OLD: model._get_options_implied_prob = MagicMock(return_value=options_prob)
NEW: model._get_options_implied_full = MagicMock(
         return_value={
             "consensus": options_prob,
             ...full dict with all keys...
         } if options_prob is not None else None
     )
```

### Fix 9: test_uw_flow_fetcher.py:147 — endpoint renamed
```
OLD: mock_client.get.assert_called_with("/stock/AAPL/flow")
NEW: mock_client.get.assert_called_with("/stock/AAPL/flow-recent")
```

### Fix 10: test_extractor.py — feature count 323 → 386
Lines 56, 74, 85: change `323` to `386`

### Fix 11: test_auth.py — add importorskip for fastapi
Add at top of `TestRequireRole` class (line 154):
```python
class TestRequireRole:
    fastapi = pytest.importorskip("fastapi")
    starlette = pytest.importorskip("starlette")
```

---

## CI Config Fix

### Fix 12: ci.yml — add --extra dashboard
**File:** `.github/workflows/ci.yml:51`
```
OLD: - run: uv sync --extra dev
NEW: - run: uv sync --extra dev --extra dashboard
```

---

## Files to modify (10):
1. `src/sibyl/monitoring/risk_analytics.py` — VaR index fix
2. `src/sibyl/domains/equities/data/estimates_fetcher.py` — revision_breadth default
3. `src/sibyl/domains/equities/data/uw_insider_fetcher.py` — remove unused import
4. `src/sibyl/domains/equities/ingestion.py` — 4x E501 line breaks
5. `src/sibyl/domains/equities/model.py` — E501 ternary
6. `src/sibyl/domains/equities/trainer.py` — E501 ternary
7. `tests/unit/monitoring/test_webhooks.py` — http → https
8. `tests/unit/trading/test_options_divergence.py` — mock target
9. `tests/unit/domains/equities/test_uw_flow_fetcher.py` — endpoint name
10. `tests/unit/domains/equities/test_extractor.py` — feature count
11. `tests/unit/monitoring/test_auth.py` — importorskip
12. `.github/workflows/ci.yml` — extra dashboard

## Verification
Run locally before push:
```bash
uv run ruff check src/sibyl/domains/equities/ src/sibyl/monitoring/
uv run pytest tests/unit/monitoring/test_risk_analytics.py tests/unit/monitoring/test_webhooks.py tests/unit/monitoring/test_auth.py tests/unit/trading/test_options_divergence.py tests/unit/domains/equities/test_uw_flow_fetcher.py tests/unit/domains/equities/test_estimates_fetcher.py tests/unit/domains/equities/test_extractor.py -q
```
Then single push to trigger one CI run.
