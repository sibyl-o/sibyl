# Crypto v17 Signal-Viability Investigation — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Determine whether the crypto v17 DL cohort has any *extractable signal to preserve* before spending any effort on ensemble decorrelation — and, if not, pivot to fixing the target/label/features that are actually blocking value.

**Architecture:** A cheap, no-training **Phase 0 diagnostic** computes — from the settlement logs that already exist — each cohort member's prediction distribution, per-member and **per-horizon** Brier-skill (with block-bootstrap confidence intervals), the cohort's Spearman correlation (recomputed + sanity-checked for near-constant degeneracy), and a calibration/label-alignment audit. A hard **decision gate** reads that verdict. Only if real per-member skill exists does decorrelation become relevant (deferred to a separate future plan). If not — the expected outcome given the Brier≈0.49 finding — Phase 1 reformulates the target (un-mix the 1d/7d/30d horizons + a magnitude-aware label) as a tournament challenger, and Phase 2 audits the feature-availability filter that may have dropped the signal.

**Tech Stack:** Python 3.13, numpy, pandas, `scipy.stats` (already deps); the existing `sibyl.research.tournament`, `sibyl.learning.adr005_gate`, `sibyl.domains.crypto.stacker_gate`, and `validator_outcomes.jsonl` / `validator_decisions.jsonl` settlement logs. Retraining (Phase 1) reuses `sibyl.domains.crypto.cohort_training.train_and_register` and `scripts/train_crypto_v17_cohort.py`.

## Global Constraints

- **This is measurement-first work. Phase 0 runs NO training and touches NO production model.** All reads are on existing logs; all writes are to `data/research/` diagnostic artifacts.
- **The decision gate is binding.** Phase 1/2 execute ONLY per the Phase-0 verdict (§Decision Gate). Do not begin Phase 1 target-reformulation before the gate is evaluated and the finding recorded.
- **Everything new enters as a tournament challenger, never a production default** (the ROADMAP cardinal rule). No change to `crypto_v16b` (production) or the live order path. New models get new `model_id`s and `status="experimental"`.
- **Prices/probabilities are floats in `[0,1]`; money stays in integer cents elsewhere** — this plan only handles probabilities + Brier scores, no money.
- **`mean_ic` in the tournament code is literally `1 − Brier`** (`src/sibyl/research/tournament.py:389-394`). A constant-0.5 predictor on a balanced binary scores Brier=0.25 → `mean_ic`=0.75. The live crypto baseline `mean_ic ≈ 0.51` → **Brier ≈ 0.49, worse than a constant** — treat "is the baseline anti-calibrated / label-misaligned?" as a live hypothesis, not an aside.
- **The diversity metric degenerates on near-constant predictions.** Spearman ranks noise when prediction std → 0. Any correlation claim in this plan must be reported alongside the per-member prediction std and the fraction of predictions in `[0.45, 0.55]`.
- **`COHORT_MEMBERS`** = `("crypto_tft_v17", "crypto_mamba_v17", "crypto_itransformer_v17", "crypto_kan_v17", "crypto_wavenet_v17")` (`src/sibyl/domains/crypto/stacker_gate.py:47`).
- **The settlement logs live on gmk** (the shadow daemon writes them). Phase-0 run steps note where to pull `data/validator_outcomes.jsonl` + `data/validator_decisions.jsonl` from; the pure computation is host-agnostic and unit-tested locally with synthetic data.
- **Crypto series are autocorrelated** — i.i.d. bootstrap over-states significance. Use a **block bootstrap** (block ≈ contiguous settlement days) for every confidence interval.

---

## File Structure

| File | Responsibility |
|---|---|
| `src/sibyl/domains/crypto/diagnostics/__init__.py` | New package marker. |
| `src/sibyl/domains/crypto/diagnostics/signal_viability.py` | **Pure** computation (no I/O): prediction-distribution stats, Brier + Brier-skill vs a constant-base-rate benchmark, block-bootstrap CI, per-horizon slicing, near-constant degeneracy flags. Unit-tested in isolation. |
| `tests/unit/domains/crypto/diagnostics/test_signal_viability.py` | Unit tests for every pure function, using hand-built synthetic prediction/outcome arrays with known answers. |
| `scripts/diagnose_crypto_cohort_signal.py` | **Impure** driver: loads `validator_outcomes.jsonl` (+ `validator_decisions.jsonl` for the horizon join), calls the pure module per member + per horizon, recomputes the cohort correlation via `cohort_prediction_correlation`, writes `data/research/crypto_v17_signal_diagnosis.{json,md}`. |
| `tests/unit/scripts/test_diagnose_crypto_cohort_signal.py` | Tests the driver's load/join/aggregate logic on a tmp-path fixture of synthetic JSONL rows. |
| `data/research/crypto_v17_signal_diagnosis.md` | Generated verdict artifact (git-ignored data dir; the human-readable output). |
| `docs/superpowers/plans/2026-07-12-crypto-v17-signal-viability.md` | This plan. |

Phase 1/2 files are listed inside their (gated) tasks.

---

## Phase 0 — The diagnostic (ALWAYS runs; no training)

### Task 1: Pure signal-viability computation module

**Files:**
- Create: `src/sibyl/domains/crypto/diagnostics/__init__.py`
- Create: `src/sibyl/domains/crypto/diagnostics/signal_viability.py`
- Test: `tests/unit/domains/crypto/diagnostics/test_signal_viability.py`

**Interfaces:**
- Consumes: nothing (pure numeric).
- Produces:
  - `prediction_distribution(probs: list[float]) -> DistributionStats` where `DistributionStats` is a frozen dataclass with `n: int`, `std: float`, `iqr: float`, `frac_in_dead_zone: float` (fraction in `[0.45, 0.55]`), `near_constant: bool` (True when `std < 0.02` or `frac_in_dead_zone > 0.9`).
  - `brier(probs: list[float], outcomes: list[int]) -> float` — mean squared error of prob vs 0/1 outcome.
  - `brier_skill(probs, outcomes) -> float` — `1 - brier(probs)/brier_constant` where `brier_constant` is the Brier of the constant base-rate predictor `p = mean(outcomes)`. Positive = beats the trivial constant; ≤0 = no skill.
  - `block_bootstrap_ci(probs, outcomes, *, block: int, n_boot: int, seed: int, stat) -> tuple[float, float]` — 95% CI (2.5/97.5 percentiles) of `stat(probs, outcomes)` resampling contiguous blocks of length `block`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/domains/crypto/diagnostics/test_signal_viability.py
import math
from sibyl.domains.crypto.diagnostics import signal_viability as sv


def test_prediction_distribution_flags_near_constant():
    stats = sv.prediction_distribution([0.50, 0.501, 0.499, 0.50, 0.502])
    assert stats.n == 5
    assert stats.std < 0.02
    assert stats.frac_in_dead_zone == 1.0
    assert stats.near_constant is True


def test_prediction_distribution_healthy_spread_not_constant():
    stats = sv.prediction_distribution([0.1, 0.9, 0.2, 0.8, 0.5])
    assert stats.near_constant is False
    assert stats.frac_in_dead_zone == 0.2  # only the 0.5


def test_brier_perfect_is_zero():
    assert sv.brier([1.0, 0.0, 1.0], [1, 0, 1]) == 0.0


def test_brier_constant_half_on_balanced_is_quarter():
    assert math.isclose(sv.brier([0.5, 0.5, 0.5, 0.5], [1, 0, 1, 0]), 0.25)


def test_brier_skill_constant_predictor_is_zero():
    # predicting the base rate exactly => zero skill over the constant benchmark
    outcomes = [1, 1, 0, 0, 1]  # base rate 0.6
    probs = [0.6] * 5
    assert math.isclose(sv.brier_skill(probs, outcomes), 0.0, abs_tol=1e-9)


def test_brier_skill_negative_when_worse_than_constant():
    # anti-correlated predictions: worse than the base-rate constant => negative skill
    outcomes = [1, 1, 1, 0, 0]
    probs = [0.0, 0.0, 0.0, 1.0, 1.0]
    assert sv.brier_skill(probs, outcomes) < 0.0


def test_block_bootstrap_ci_brackets_point_estimate():
    outcomes = [1, 0] * 50
    probs = [0.9, 0.1] * 50  # strong skill
    lo, hi = sv.block_bootstrap_ci(
        probs, outcomes, block=5, n_boot=200, seed=7, stat=sv.brier_skill
    )
    point = sv.brier_skill(probs, outcomes)
    assert lo <= point <= hi
    assert lo > 0.0  # strong-skill CI excludes zero
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/unit/domains/crypto/diagnostics/test_signal_viability.py -q`
Expected: FAIL — `ModuleNotFoundError: sibyl.domains.crypto.diagnostics`.

- [ ] **Step 3: Implement the pure module**

```python
# src/sibyl/domains/crypto/diagnostics/__init__.py
"""Read-only signal-viability diagnostics for the crypto cohort."""
```

```python
# src/sibyl/domains/crypto/diagnostics/signal_viability.py
"""Pure signal-viability computations (no I/O).

Answers "is there any extractable signal to preserve?" before any
decorrelation/retraining work. Every function is deterministic and
unit-tested with synthetic arrays; the impure driver
(scripts/diagnose_crypto_cohort_signal.py) feeds these from the
settlement logs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np

DEAD_ZONE = (0.45, 0.55)
NEAR_CONSTANT_STD = 0.02
NEAR_CONSTANT_DEAD_FRAC = 0.9


@dataclass(frozen=True)
class DistributionStats:
    n: int
    std: float
    iqr: float
    frac_in_dead_zone: float
    near_constant: bool


def prediction_distribution(probs: list[float]) -> DistributionStats:
    arr = np.asarray(probs, dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return DistributionStats(0, 0.0, 0.0, 0.0, True)
    std = float(arr.std())
    q75, q25 = np.percentile(arr, [75, 25])
    iqr = float(q75 - q25)
    in_zone = np.logical_and(arr >= DEAD_ZONE[0], arr <= DEAD_ZONE[1])
    frac = float(in_zone.mean())
    near_constant = std < NEAR_CONSTANT_STD or frac > NEAR_CONSTANT_DEAD_FRAC
    return DistributionStats(n, std, iqr, frac, near_constant)


def brier(probs: list[float], outcomes: list[int]) -> float:
    p = np.asarray(probs, dtype=np.float64)
    y = np.asarray(outcomes, dtype=np.float64)
    if p.size == 0:
        return float("nan")
    return float(np.mean((p - y) ** 2))


def brier_skill(probs: list[float], outcomes: list[int]) -> float:
    """Brier skill vs the constant base-rate predictor. >0 beats trivial."""
    y = np.asarray(outcomes, dtype=np.float64)
    if y.size == 0:
        return float("nan")
    base_rate = float(y.mean())
    ref = float(np.mean((base_rate - y) ** 2))
    if ref == 0.0:  # single-class window: skill undefined, call it 0
        return 0.0
    return 1.0 - brier(probs, outcomes) / ref


def block_bootstrap_ci(
    probs: list[float],
    outcomes: list[int],
    *,
    block: int,
    n_boot: int,
    seed: int,
    stat: Callable[[list[float], list[int]], float],
) -> tuple[float, float]:
    """95% CI of `stat` via contiguous-block resampling (autocorrelation-safe)."""
    p = np.asarray(probs, dtype=np.float64)
    y = np.asarray(outcomes, dtype=np.int64)
    n = p.size
    if n == 0 or block <= 0:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    n_blocks = int(np.ceil(n / block))
    vals: list[float] = []
    for _ in range(n_boot):
        starts = rng.integers(0, n, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + block) % n for s in starts])[:n]
        vals.append(stat(p[idx].tolist(), y[idx].tolist()))
    lo, hi = np.percentile(vals, [2.5, 97.5])
    return (float(lo), float(hi))
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/unit/domains/crypto/diagnostics/test_signal_viability.py -q`
Expected: PASS (7 passed).

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/domains/crypto/diagnostics/ tests/unit/domains/crypto/diagnostics/
git commit -m "feat(crypto): pure signal-viability diagnostics (Brier-skill, block-bootstrap, near-constant flags)"
```

---

### Task 2: The diagnostic driver — load logs, compute per-member + per-horizon, emit verdict

**Files:**
- Create: `scripts/diagnose_crypto_cohort_signal.py`
- Test: `tests/unit/scripts/test_diagnose_crypto_cohort_signal.py`

**Interfaces:**
- Consumes: `signal_viability.{prediction_distribution,brier,brier_skill,block_bootstrap_ci}` (Task 1); `sibyl.research.tournament.cohort_prediction_correlation`; `sibyl.domains.crypto.stacker_gate.COHORT_MEMBERS`.
- Produces:
  - `load_outcomes(path) -> list[dict]` — parse `validator_outcomes.jsonl`, keep rows with `domain == "crypto"`, a numeric `signal_predicted_prob`, and a `model_id` in `COHORT_MEMBERS`.
  - `horizon_of(contract_id: str) -> str` — map a crypto contract_id to its horizon bucket (`"1d"`/`"7d"`/`"30d"`/`"other"`) using the same expiry parse the settler uses (`scripts/settle_crypto_cohort_outcomes.py`); when unknown, `"other"`.
  - `diagnose(outcomes, *, members, block, n_boot, seed) -> dict` — the full verdict dict (per-member distribution + brier-skill + CI; per-(member,horizon) brier-skill; cohort correlation echo; a top-level `verdict` string in `{"NO_SIGNAL","POSSIBLE_SIGNAL","BROKEN_CALIBRATION"}`).
  - `main()` — CLI writing the `.json` + `.md` artifacts.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/scripts/test_diagnose_crypto_cohort_signal.py
import json
import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "diag", Path("scripts/diagnose_crypto_cohort_signal.py")
)
diag = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(diag)


def _row(model_id, cid, p, y):
    return {
        "domain": "crypto",
        "model_id": model_id,
        "contract_id": cid,
        "signal_predicted_prob": p,
        "actual_outcome_yes": y,
        "settled_at": "2026-07-01T00:00:00+00:00",
    }


def test_load_outcomes_filters_non_crypto_and_bad_probs(tmp_path):
    f = tmp_path / "o.jsonl"
    lines = [
        _row("crypto_tft_v17", "KXBTC-1", 0.5, 1),
        {**_row("crypto_tft_v17", "KXBTC-2", None, 0), "signal_predicted_prob": None},
        {**_row("nfl_v4", "KXNFL-1", 0.5, 1), "domain": "nfl"},
    ]
    f.write_text("\n".join(json.dumps(r) for r in lines))
    rows = diag.load_outcomes(str(f))
    assert len(rows) == 1
    assert rows[0]["contract_id"] == "KXBTC-1"


def test_diagnose_reports_no_signal_on_near_constant(tmp_path):
    # every member predicts ~0.5 on a balanced outcome stream => no signal
    rows = []
    for m in ["crypto_tft_v17", "crypto_mamba_v17"]:
        for i in range(60):
            rows.append(_row(m, f"KXBTC-{i}", 0.5 + 0.001 * (i % 2), i % 2))
    out = diag.diagnose(rows, members=["crypto_tft_v17", "crypto_mamba_v17"],
                        block=5, n_boot=100, seed=1)
    assert out["verdict"] == "NO_SIGNAL"
    assert out["members"]["crypto_tft_v17"]["distribution"]["near_constant"] is True
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `uv run pytest tests/unit/scripts/test_diagnose_crypto_cohort_signal.py -q`
Expected: FAIL — `FileNotFoundError`/`AttributeError` (script not written).

- [ ] **Step 3: Implement the driver**

```python
# scripts/diagnose_crypto_cohort_signal.py
"""Phase-0 crypto v17 signal-viability diagnostic (no training).

Reads the settlement logs the shadow cohort already produces and answers:
is there any per-member skill to preserve, or is the 0.987 correlation a
symptom of near-constant / anti-calibrated predictors on a weak target?

Verdict logic:
  NO_SIGNAL          — no member's Brier-skill CI clears 0, or all members
                       are near-constant.
  BROKEN_CALIBRATION — at least one member has a Brier WORSE than the
                       constant base-rate benchmark by a CI-significant
                       margin (negative skill, CI upper bound < 0): points
                       at a label-sign / calibration bug, not just no signal.
  POSSIBLE_SIGNAL    — at least one member's Brier-skill CI lower bound > 0.

Usage:
  uv run python scripts/diagnose_crypto_cohort_signal.py \
      --outcomes data/validator_outcomes.jsonl \
      --out data/research/crypto_v17_signal_diagnosis
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.diagnostics import signal_viability as sv
from sibyl.domains.crypto.stacker_gate import COHORT_MEMBERS


def load_outcomes(path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    p = Path(path)
    if not p.exists():
        return rows
    members = set(COHORT_MEMBERS)
    with p.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("domain") != "crypto":
                continue
            if r.get("model_id") not in members:
                continue
            prob = r.get("signal_predicted_prob")
            if not isinstance(prob, (int, float)):
                continue
            rows.append(r)
    return rows


def horizon_of(contract_id: str) -> str:
    """Bucket a contract by its expiry tenor.

    Crypto cohort contract_ids encode the settlement date; the settler
    (scripts/settle_crypto_cohort_outcomes.py) already parses it. Here we
    only need the coarse tenor for slicing; unknown -> "other". Kept
    deliberately simple + defensive so a parse miss never crashes the
    diagnostic (it degrades to the "other" bucket).
    """
    cid = contract_id.upper()
    if "-1D" in cid or "1DAY" in cid:
        return "1d"
    if "-7D" in cid or "7DAY" in cid or "-1W" in cid:
        return "7d"
    if "-30D" in cid or "30DAY" in cid or "-1M" in cid:
        return "30d"
    return "other"


def _member_report(rows: list[dict[str, Any]], *, block: int, n_boot: int, seed: int) -> dict[str, Any]:
    probs = [float(r["signal_predicted_prob"]) for r in rows]
    outcomes = [int(r["actual_outcome_yes"]) for r in rows if r.get("actual_outcome_yes") is not None]
    # align: only rows with a settled outcome contribute to skill
    paired = [(float(r["signal_predicted_prob"]), int(r["actual_outcome_yes"]))
              for r in rows if r.get("actual_outcome_yes") is not None]
    dist = sv.prediction_distribution(probs)
    if len(paired) < block:
        return {"n": len(paired), "distribution": dist.__dict__,
                "brier_skill": None, "ci": [None, None], "insufficient": True}
    pp = [a for a, _ in paired]
    yy = [b for _, b in paired]
    skill = sv.brier_skill(pp, yy)
    lo, hi = sv.block_bootstrap_ci(pp, yy, block=block, n_boot=n_boot, seed=seed, stat=sv.brier_skill)
    return {"n": len(paired), "distribution": dist.__dict__,
            "brier": sv.brier(pp, yy), "brier_skill": skill, "ci": [lo, hi], "insufficient": False}


def diagnose(outcomes: list[dict[str, Any]], *, members: list[str],
             block: int, n_boot: int, seed: int) -> dict[str, Any]:
    per_member: dict[str, Any] = {}
    per_member_horizon: dict[str, Any] = {}
    any_positive = False
    any_broken = False
    all_constant = True
    for m in members:
        mrows = [r for r in outcomes if r["model_id"] == m]
        rep = _member_report(mrows, block=block, n_boot=n_boot, seed=seed)
        per_member[m] = rep
        if not rep["distribution"]["near_constant"]:
            all_constant = False
        if not rep.get("insufficient"):
            lo, hi = rep["ci"]
            if lo is not None and lo > 0:
                any_positive = True
            if hi is not None and hi < 0:
                any_broken = True
        # per-horizon slice
        by_h: dict[str, list[dict[str, Any]]] = {}
        for r in mrows:
            by_h.setdefault(horizon_of(r["contract_id"]), []).append(r)
        per_member_horizon[m] = {
            h: _member_report(hr, block=block, n_boot=n_boot, seed=seed)
            for h, hr in by_h.items()
        }
    if any_positive:
        verdict = "POSSIBLE_SIGNAL"
    elif any_broken:
        verdict = "BROKEN_CALIBRATION"
    else:
        verdict = "NO_SIGNAL"
    return {
        "verdict": verdict,
        "all_members_near_constant": all_constant,
        "members": per_member,
        "members_by_horizon": per_member_horizon,
        "n_members": len(members),
    }


def _render_md(result: dict[str, Any]) -> str:
    lines = [f"# Crypto v17 signal-viability diagnosis", "",
             f"**Verdict: `{result['verdict']}`**  ",
             f"all members near-constant: `{result['all_members_near_constant']}`", "",
             "| member | n | pred std | dead-zone frac | near-const | Brier-skill | 95% CI |",
             "|---|---|---|---|---|---|---|"]
    for m, rep in result["members"].items():
        d = rep["distribution"]
        skill = rep.get("brier_skill")
        ci = rep.get("ci", [None, None])
        lines.append(
            f"| {m} | {rep['n']} | {d['std']:.4f} | {d['frac_in_dead_zone']:.2f} | "
            f"{d['near_constant']} | {skill if skill is None else f'{skill:+.4f}'} | "
            f"[{ci[0]}, {ci[1]}] |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--outcomes", default="data/validator_outcomes.jsonl")
    ap.add_argument("--out", default="data/research/crypto_v17_signal_diagnosis")
    ap.add_argument("--block", type=int, default=10)
    ap.add_argument("--n-boot", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=17)
    args = ap.parse_args()

    rows = load_outcomes(args.outcomes)
    result = diagnose(rows, members=list(COHORT_MEMBERS),
                      block=args.block, n_boot=args.n_boot, seed=args.seed)
    # echo the existing cohort correlation next to our distribution stats
    try:
        from sibyl.research.tournament import cohort_prediction_correlation
        result["cohort_correlation"] = cohort_prediction_correlation(
            list(COHORT_MEMBERS), outcomes_path=args.outcomes, min_overlap=30
        )
    except Exception as exc:  # noqa: BLE001 — diagnostic must never crash on the echo
        result["cohort_correlation"] = {"error": str(exc)}

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(result, indent=2, default=str))
    out.with_suffix(".md").write_text(_render_md(result))
    print(f"verdict={result['verdict']} -> {out.with_suffix('.md')}")


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `uv run pytest tests/unit/scripts/test_diagnose_crypto_cohort_signal.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Run the diagnostic on real gmk logs**

Pull the logs the shadow daemon produces, then run the diagnostic:

```bash
# from the Mac worktree — copy the two settlement logs off gmk
scp gmk:/home/sibyl/sibyl/data/validator_outcomes.jsonl /tmp/vo.jsonl
uv run python scripts/diagnose_crypto_cohort_signal.py \
    --outcomes /tmp/vo.jsonl --out data/research/crypto_v17_signal_diagnosis
cat data/research/crypto_v17_signal_diagnosis.md
```

Expected: a printed `verdict=...` line and the rendered table. **Record the verdict + the per-member `pred std`, `dead-zone frac`, and `Brier-skill CI` in the plan's execution notes — this is the input to the Decision Gate below.**

- [ ] **Step 6: Commit**

```bash
git add scripts/diagnose_crypto_cohort_signal.py tests/unit/scripts/test_diagnose_crypto_cohort_signal.py
git commit -m "feat(crypto): Phase-0 cohort signal-viability diagnostic driver + verdict"
```

---

### Task 3: Horizon-encoding audit — does the training feature row see its own label horizon?

*The panel hypothesised the cohort is forced to the pooled base rate because 1d/7d/30d labels are mixed with no horizon signal. The feature set DOES contain `tte_days` / `days_to_deribit_expiry` — so this must be verified, not assumed: is the **synthetic training label's** `expiry_days` actually reflected in the feature row the model trains on?*

**Files:**
- Create: `scripts/audit_cohort_horizon_encoding.py`
- Test: `tests/unit/scripts/test_audit_cohort_horizon_encoding.py`

**Interfaces:**
- Consumes: `sibyl.domains.crypto.training.sample_generation` (the sample builder) + `CryptoFeatureExtractor().feature_names()`.
- Produces: `horizon_encoded(sample_df, feature_cols) -> HorizonEncodingReport` with fields `has_tenor_feature: bool`, `tenor_feature_names: list[str]`, `tenor_varies_with_label_horizon: bool | None`, `note: str`. `tenor_varies_with_label_horizon` is the load-bearing bit: group the sample rows by their label's `expiry_days`, and check whether any candidate tenor feature (`tte_days`, `days_to_*expiry`) has a group-mean that actually tracks `expiry_days`. `None` if the sample_df lacks an `expiry_days` column to group on.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/scripts/test_audit_cohort_horizon_encoding.py
import importlib.util
from pathlib import Path
import pandas as pd

_SPEC = importlib.util.spec_from_file_location(
    "haudit", Path("scripts/audit_cohort_horizon_encoding.py")
)
haudit = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(haudit)


def test_tenor_tracks_label_horizon_when_encoded():
    df = pd.DataFrame({
        "expiry_days": [1, 1, 7, 7, 30, 30],
        "tte_days": [1, 1, 7, 7, 30, 30],
        "other_feat": [0.1, 0.2, 0.1, 0.2, 0.1, 0.2],
    })
    rep = haudit.horizon_encoded(df, ["tte_days", "other_feat"])
    assert rep.has_tenor_feature is True
    assert "tte_days" in rep.tenor_feature_names
    assert rep.tenor_varies_with_label_horizon is True


def test_tenor_flat_across_horizons_is_the_bug():
    df = pd.DataFrame({
        "expiry_days": [1, 1, 7, 7, 30, 30],
        "tte_days": [5, 5, 5, 5, 5, 5],  # constant — does NOT track the label
        "other_feat": [0.1, 0.2, 0.1, 0.2, 0.1, 0.2],
    })
    rep = haudit.horizon_encoded(df, ["tte_days", "other_feat"])
    assert rep.tenor_varies_with_label_horizon is False
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `uv run pytest tests/unit/scripts/test_audit_cohort_horizon_encoding.py -q`
Expected: FAIL (script missing).

- [ ] **Step 3: Implement the audit**

```python
# scripts/audit_cohort_horizon_encoding.py
"""Audit whether the cohort's training features encode the label horizon.

If the 1d/7d/30d label horizons are mixed into one BCE target and NO
feature tells the model which horizon a row belongs to, the loss-optimal
output is the pooled base rate (~0.5) — the panel's leading root-cause
hypothesis for the collapse. This script decides it empirically.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass

import pandas as pd

TENOR_CANDIDATES = ("tte_days", "days_to_deribit_expiry", "days_to_btc_futures_expiry")


@dataclass(frozen=True)
class HorizonEncodingReport:
    has_tenor_feature: bool
    tenor_feature_names: list[str]
    tenor_varies_with_label_horizon: bool | None
    note: str


def horizon_encoded(sample_df: pd.DataFrame, feature_cols: list[str]) -> HorizonEncodingReport:
    present = [c for c in TENOR_CANDIDATES if c in feature_cols and c in sample_df.columns]
    if "expiry_days" not in sample_df.columns:
        return HorizonEncodingReport(
            bool(present), present, None,
            "sample_df has no 'expiry_days' column to group on; cannot decide.",
        )
    if not present:
        return HorizonEncodingReport(
            False, [], False,
            "NO tenor feature in feature_cols — model cannot distinguish horizons; "
            "mixed-horizon label collapses to the pooled base rate.",
        )
    varies = False
    for c in present:
        means = sample_df.groupby("expiry_days")[c].mean()
        if means.nunique() > 1 and float(means.std()) > 1e-6:
            varies = True
            break
    return HorizonEncodingReport(
        True, present, varies,
        "tenor feature tracks label horizon" if varies
        else "tenor feature present but does NOT vary with label horizon — effectively hidden",
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples-cache", required=True,
                    help="parquet produced by scripts/train_crypto_v17_cohort.py --samples-cache")
    args = ap.parse_args()
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    df = pd.read_parquet(args.samples_cache)
    feature_cols = [c for c in CryptoFeatureExtractor().feature_names() if c in df.columns]
    rep = horizon_encoded(df, feature_cols)
    print(rep)


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `uv run pytest tests/unit/scripts/test_audit_cohort_horizon_encoding.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Run against a real sample cache + record the finding**

```bash
# generate (or reuse) a sample cache, then audit it
uv run python scripts/train_crypto_v17_cohort.py --samples-cache /tmp/samples.parquet --dry-run || true
uv run python scripts/audit_cohort_horizon_encoding.py --samples-cache /tmp/samples.parquet
```
Expected: a `HorizonEncodingReport`. **Record `tenor_varies_with_label_horizon` — `False`/`None` confirms the mixed-horizon root cause and directly scopes Phase 1.**

- [ ] **Step 6: Commit**

```bash
git add scripts/audit_cohort_horizon_encoding.py tests/unit/scripts/test_audit_cohort_horizon_encoding.py
git commit -m "feat(crypto): audit whether cohort features encode the label horizon (mixed-horizon root-cause check)"
```

---

### Task 4: Calibration / label-alignment audit — is Brier≈0.49 a bug or genuine?

*`mean_ic = 1 − Brier ≈ 0.51` means Brier ≈ 0.49 — worse than a constant-0.5 predictor (0.25). Either the target is genuinely anti-predictable, or predicted-prob is misaligned with the settled outcome (sign flip, or `signal_predicted_prob` is P(NO) while `actual_outcome_yes` is YES). This task decides which, cheaply.*

**Files:**
- Modify: `src/sibyl/domains/crypto/diagnostics/signal_viability.py` (add `reliability_curve` + `flip_test`)
- Modify: `tests/unit/domains/crypto/diagnostics/test_signal_viability.py`

**Interfaces:**
- Produces:
  - `reliability_curve(probs, outcomes, *, bins=10) -> list[tuple[float, float, int]]` — `(mean_pred, observed_freq, count)` per probability bin. A well-calibrated model has `mean_pred ≈ observed_freq`; a **downward-sloping** curve (high pred → low freq) is a sign flip.
  - `flip_test(probs, outcomes) -> dict` — Brier of `probs` vs Brier of `1 − probs`; if `1 − probs` scores materially better, the label/prob polarity is inverted somewhere in the pipeline.

- [ ] **Step 1: Add the failing tests**

```python
def test_flip_test_detects_inverted_polarity():
    from sibyl.domains.crypto.diagnostics import signal_viability as sv
    outcomes = [1, 1, 1, 0, 0, 0]
    probs = [0.1, 0.2, 0.0, 0.9, 0.8, 1.0]  # confidently backwards
    res = sv.flip_test(probs, outcomes)
    assert res["brier_flipped"] < res["brier_raw"]
    assert res["polarity_inverted"] is True


def test_reliability_curve_monotone_for_calibrated():
    from sibyl.domains.crypto.diagnostics import signal_viability as sv
    probs = [0.05] * 20 + [0.95] * 20
    outcomes = [0] * 19 + [1] + [1] * 19 + [0]
    curve = sv.reliability_curve(probs, outcomes, bins=2)
    # low bin observed freq < high bin observed freq
    assert curve[0][1] < curve[-1][1]
```

- [ ] **Step 2: Run to verify fail**

Run: `uv run pytest tests/unit/domains/crypto/diagnostics/test_signal_viability.py -k "flip or reliability" -q`
Expected: FAIL (functions missing).

- [ ] **Step 3: Implement**

```python
# append to src/sibyl/domains/crypto/diagnostics/signal_viability.py

def reliability_curve(probs: list[float], outcomes: list[int], *, bins: int = 10) -> list[tuple[float, float, int]]:
    p = np.asarray(probs, dtype=np.float64)
    y = np.asarray(outcomes, dtype=np.float64)
    edges = np.linspace(0.0, 1.0, bins + 1)
    out: list[tuple[float, float, int]] = []
    for i in range(bins):
        lo, hi = edges[i], edges[i + 1]
        mask = (p >= lo) & (p < hi) if i < bins - 1 else (p >= lo) & (p <= hi)
        if not mask.any():
            continue
        out.append((float(p[mask].mean()), float(y[mask].mean()), int(mask.sum())))
    return out


def flip_test(probs: list[float], outcomes: list[int]) -> dict:
    raw = brier(probs, outcomes)
    flipped = brier([1.0 - x for x in probs], outcomes)
    return {
        "brier_raw": raw,
        "brier_flipped": flipped,
        "polarity_inverted": bool(flipped < raw - 1e-9),
    }
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/domains/crypto/diagnostics/test_signal_viability.py -q`
Expected: PASS (all, incl. the 2 new).

- [ ] **Step 5: Wire into the driver + re-run on gmk logs**

Add to `diagnose()` a per-member `flip = sv.flip_test(pp, yy)` and `reliability = sv.reliability_curve(pp, yy)` in `_member_report`, and surface `polarity_inverted` in the markdown table. Re-run Step-5 of Task 2. **If any member shows `polarity_inverted: True`, the Brier≈0.49 is a pipeline bug — record it; fixing that alignment is a prerequisite that supersedes both decorrelation AND target reformulation.**

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/domains/crypto/diagnostics/signal_viability.py scripts/diagnose_crypto_cohort_signal.py tests/unit/domains/crypto/diagnostics/test_signal_viability.py
git commit -m "feat(crypto): calibration + polarity flip-test in the cohort diagnostic"
```

---

## Decision Gate (evaluate AFTER Task 4; binding)

Read `data/research/crypto_v17_signal_diagnosis.md` and record the branch taken:

| Phase-0 finding | Branch |
|---|---|
| Any member `polarity_inverted: True` | **Fix the label/prob alignment first** (a bug, not a modeling problem). Re-run Phase 0. Everything else waits. |
| `verdict == POSSIBLE_SIGNAL` (a member's Brier-skill CI lower bound > 0) | Real signal exists → **decorrelation becomes relevant again**; scope it as a *separate* plan (horizon-specialization + random-subspace, NCL only as last resort). This plan stops here, having done its job. |
| `verdict == NO_SIGNAL` AND horizon audit shows tenor NOT encoded | **Phase 1** (un-mix horizons) is the highest-leverage fix. Proceed to Phase 1. |
| `verdict == NO_SIGNAL` AND horizon IS encoded | The target itself is too weak → **Phase 1B** (magnitude-aware target) + **Phase 2** (feature audit). |
| `verdict == BROKEN_CALIBRATION` without a clean polarity flip | Treat as NO_SIGNAL + a calibration concern → Phase 1 + Phase 2, and add a calibration re-fit step. |

---

## Phase 1 — Target reformulation (GATED: runs only if the gate routes here)

*The two changes the panel converged on, each entering as a tournament challenger measured against `crypto_v16b`. Do them ONE AT A TIME (ablation discipline) — un-mix horizons first (it's the cheaper, higher-confidence fix), re-measure, then the magnitude-aware target only if un-mixing alone doesn't lift Brier-skill above 0.*

### Task 5 (gated): Per-horizon label separation

**Files:**
- Modify: `src/sibyl/domains/crypto/training/sample_generation.py` (add an `expiry_days` column to every emitted sample row if absent, and a `horizon_filter` param)
- Modify: `scripts/train_crypto_v17_cohort.py` (add `--horizon {1,7,30}` to train a horizon-scoped cohort as `crypto_<arch>_v17_h<N>`)
- Test: `tests/unit/domains/crypto/test_sample_generation_horizon.py`

**Approach (concrete):** emit `expiry_days` on each sample; add `--horizon N` that filters `sample_df` to `expiry_days == N` before training; register the resulting members under `crypto_<arch>_v17_h<N>` (new model_ids, `status="experimental"`, `tags=["dl_expert"]`). Shadow each horizon cohort via a copied config/unit (per the safe-shadow recipe: new `configs/paper_crypto_v17_cohort_h<N>.toml` + `sibyl-paper-crypto-v17-cohort-h<N>.service`). **Exit:** the single best horizon-scoped member's Brier-skill CI lower bound > 0 on ≥30 settled obs — i.e. a horizon actually carries signal.

- [ ] Step 1: failing test asserting `generate_samples(..., horizon_filter=7)` returns only `expiry_days == 7` rows.
- [ ] Step 2: run → fail.
- [ ] Step 3: implement `expiry_days` emission + `horizon_filter`.
- [ ] Step 4: run → pass.
- [ ] Step 5: train a 7d-only cohort on gmk (`--horizon 7 --overwrite`), shadow it, accrue ≥30 settlements, re-run the Task-2 diagnostic scoped to the `_h7` members.
- [ ] Step 6: commit.

### Task 6 (gated): Magnitude-aware target (triple-barrier)

**Files:**
- Create: `src/sibyl/domains/crypto/training/triple_barrier.py` (pure labeler: given a price path + up/down/vertical barriers → label ∈ {−1,0,+1})
- Modify: `sample_generation.py` (a `label_kind={"digital","triple_barrier"}` switch)
- Test: `tests/unit/domains/crypto/training/test_triple_barrier.py`

**Approach (concrete):** implement López de Prado triple-barrier labeling (first-touch of a volatility-scaled up/down barrier within the horizon, else the vertical/time barrier). Add `label_kind` to the sample builder; register a `crypto_<arch>_v17_tb` cohort. **Exit:** a triple-barrier member's Brier-skill (mapped to a directional binary for gate-compat) CI lower bound > 0 — i.e. the magnitude-aware target carries more signal than the digital option. If neither un-mixing nor triple-barrier lifts skill above 0, **stop and record that this feature/data regime has no learnable crypto directional signal at these horizons** (a legitimate, valuable negative result — feeds the ROADMAP "negative-result registry" backlog item).

- [ ] Step 1: failing test on `triple_barrier_label(prices, up, down, horizon)` with a hand-built path that touches the up barrier first → +1.
- [ ] Step 2: run → fail.
- [ ] Step 3: implement the pure labeler.
- [ ] Step 4: run → pass.
- [ ] Step 5: train + shadow a `_tb` cohort; re-run the diagnostic.
- [ ] Step 6: commit.

---

## Phase 2 — Feature-availability audit (GATED: runs with Phase 1B)

### Task 7 (gated): Univariate IC of the dropped features

**Files:**
- Create: `scripts/audit_crypto_feature_availability.py`
- Test: `tests/unit/scripts/test_audit_crypto_feature_availability.py`

**Approach (concrete):** the current `train_crypto_v17_cohort.py` 50%-availability filter drops ~90 of 223 features. Compute each *dropped* feature's univariate rank-IC vs the (reformulated) label on the rows where it *is* present. If any dropped feature has a materially non-zero IC (CI excludes 0 via block bootstrap), the filter is removing signal — replace the hard 50% cut with a per-feature availability-weighted imputation or a signal-aware keep-list. **Exit:** a ranked table of dropped-feature ICs + a recommendation (raise/lower the threshold, or keep specific sparse features). This is diagnostic — it informs the filter, it doesn't blindly re-add columns.

- [ ] Step 1: failing test on `univariate_ic(feature_values, labels)` returning Spearman + a block-bootstrap CI.
- [ ] Step 2: run → fail.
- [ ] Step 3: implement.
- [ ] Step 4: run → pass.
- [ ] Step 5: run on the real panel; record the dropped-feature IC table.
- [ ] Step 6: commit.

---

## What this plan explicitly does NOT do

- **No decorrelation work** (seeds / random-subspace / bagging / NCL). Deferred to a *separate* plan, gated on Phase 0 finding `POSSIBLE_SIGNAL`. The panel was unanimous that decorrelating a near-constant / no-skill cohort produces "five differently-wrong models" whose stacker overfits — so decorrelation is downstream of proven per-member skill, not a prerequisite for it.
- **No production changes.** `crypto_v16b` and the live order path are untouched throughout. Everything is `experimental` shadow.
- **No stacker re-enable.** `SIBYL_CRYPTO_STACKER_ENABLED` stays off; re-enabling is v1.4 and depends on this investigation's outcome.

## Self-review notes

- **Spec coverage:** Phase 0 (diagnose) → gate → Phase 1 (target) / Phase 2 (features), decorrelation deferred — matches the brief. ✅
- **The Brier-worse-than-constant finding** is elevated to a first-class task (Task 4 flip/calibration), not buried. ✅
- **Ablation discipline** (one knob at a time: un-mix before triple-barrier; horizon before features) honors the v8-levers lesson. ✅
- **Every CI uses a block bootstrap** (autocorrelation-safe), per the panel + Global Constraints. ✅
- **Type consistency:** `signal_viability.brier_skill`/`brier`/`prediction_distribution`/`block_bootstrap_ci`/`reliability_curve`/`flip_test` are the only cross-task signatures and are used identically in Tasks 2 & 4. ✅
