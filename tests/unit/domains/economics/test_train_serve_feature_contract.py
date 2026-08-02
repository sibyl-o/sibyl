"""Train/serve feature-NAME contract for the economics Bayesian experts.

The economics production model is the only one trained outside Python: R/Stan
mints the posterior, and :class:`EconomicsFeatureExtractor` supplies the
features at serve time. Nothing structurally forced those two halves to agree
on *names*, and they silently drifted apart:

* ``train_economics_payrolls.R`` declared ``unemployment_level``; the extractor
  emits the same quantity (latest ``UNRATE``) as ``prior_unemployment``.
  Coefficient ~-479, so substituting 0.0 for the absent key deleted a ~-1965
  contribution and priced every configured KXPAYROLLS strike at 0.98 with the
  model's maximum confidence.
* ``train_economics_gdp.R`` declared ``icsa_level`` (trailing-quarter mean of
  initial claims); the extractor emitted no such feature at all.

The 0.0-substitution was removed separately (``_require_declared_features``),
which converted the fabrication into an abstention — the experts went from
*wrong* to *dead*. Neither state is acceptable, and neither would have been
caught by any existing test, because **nothing asserted that a training-time
declaration is something the serving-time extractor can actually produce.**

These tests are that assertion. They bind both ends of the contract:

1. :func:`test_shipped_artifact_declares_only_emittable_features` — the
   artifacts that are actually loaded in production.
2. :func:`test_r_training_script_declares_only_emittable_features` — the R
   sources, which catch a new name the moment it is *written*, before any
   retrain has produced an artifact to inspect.

If you add a feature to an R training script, add it to the extractor too.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
MODELS_DIR = REPO_ROOT / "models"
R_TRAIN_DIR = REPO_ROOT / "src" / "sibyl" / "domains" / "economics" / "bayesian"

# ``PAYROLLS_FEATURE_NAMES <- c(...)``, ``FEATURE_NAMES_V2 <- c(...)``, etc.
_R_FEATURE_VECTOR = re.compile(r"^[A-Z0-9_]*FEATURE_NAMES[A-Z0-9_]*\s*<-\s*c\(", re.MULTILINE)


def _emittable_feature_names() -> set[str]:
    """Every feature name the serving-time extractor can produce."""
    from sibyl.domains.economics.features import EconomicsFeatureExtractor

    return set(EconomicsFeatureExtractor().feature_names())


def _economics_posterior_paths() -> list[Path]:
    """Every economics Bayesian posterior artifact checked into the repo."""
    return sorted(MODELS_DIR.glob("economics_*/bayesian/**/posterior.json"))


def _parse_r_feature_vectors(source: str) -> dict[str, list[str]]:
    """Extract ``<NAME>FEATURE_NAMES<...> <- c("a", "b", ...)`` declarations.

    Comments are stripped line-wise before the string literals are pulled out;
    no feature name contains ``#``, so this cannot eat a real name.
    """
    out: dict[str, list[str]] = {}
    for match in _R_FEATURE_VECTOR.finditer(source):
        var_name = source[match.start() : match.end()].split("<-")[0].strip()
        # Walk to the matching close paren of the ``c(`` we just matched.
        depth = 1
        idx = match.end()
        while idx < len(source) and depth:
            if source[idx] == "(":
                depth += 1
            elif source[idx] == ")":
                depth -= 1
            idx += 1
        body = source[match.end() : idx - 1]
        uncommented = "\n".join(line.split("#", 1)[0] for line in body.splitlines())
        out[var_name] = re.findall(r'"([^"]+)"', uncommented)
    return out


def _r_training_scripts() -> list[Path]:
    return sorted(R_TRAIN_DIR.glob("train_economics*.R"))


# --- Guard against the guard going vacuous ---------------------------------


def test_contract_inputs_are_discoverable():
    """A silently-empty corpus would make every check below vacuously green."""
    artifacts = _economics_posterior_paths()
    assert len(artifacts) >= 4, (
        f"expected the v3 global + 3 per-indicator artifacts, got {artifacts}"
    )
    names = {p.name for p in _r_training_scripts()}
    assert {
        "train_economics_cpi.R",
        "train_economics_gdp.R",
        "train_economics_payrolls.R",
        "train_economics_v3.R",
    } <= names, f"missing R training scripts: {names}"
    assert len(_emittable_feature_names()) > 50


# --- The contract ----------------------------------------------------------


@pytest.mark.parametrize(
    "posterior_path", _economics_posterior_paths(), ids=lambda p: str(p.relative_to(MODELS_DIR))
)
def test_shipped_artifact_declares_only_emittable_features(posterior_path: Path):
    """Every feature a shipped posterior declares must be one the extractor emits.

    A declared-but-never-emitted name is train/serve schema drift. It does not
    fail loudly on its own: the expert either fabricates (0.0 substitution) or
    abstains entirely (``_require_declared_features``). Both are silent.
    """
    declared = json.loads(posterior_path.read_text()).get("feature_names") or []
    assert declared, f"{posterior_path} declares no feature_names"
    orphans = sorted(set(declared) - _emittable_feature_names())
    assert not orphans, (
        f"{posterior_path.relative_to(REPO_ROOT)} declares {len(orphans)} feature(s) "
        f"EconomicsFeatureExtractor never emits: {orphans}. The expert cannot score "
        f"this artifact — it will raise MissingFeatureError and abstain to the "
        f"rule-based path. Emit these names from the extractor, or retrain the "
        f"artifact against names the extractor already produces."
    )


@pytest.mark.parametrize("script_path", _r_training_scripts(), ids=lambda p: p.name)
def test_r_training_script_declares_only_emittable_features(script_path: Path):
    """R training declarations must name features the Python extractor emits.

    This is the earlier tripwire: it reddens when someone *writes* a new
    feature name in R, rather than waiting for the retrained artifact to reach
    a model directory.
    """
    vectors = _parse_r_feature_vectors(script_path.read_text())
    assert vectors, f"no FEATURE_NAMES vector parsed out of {script_path.name}"
    emittable = _emittable_feature_names()
    problems = {
        var: sorted(set(declared) - emittable)
        for var, declared in vectors.items()
        if set(declared) - emittable
    }
    assert not problems, (
        f"{script_path.name} declares training features the Python extractor "
        f"never emits: {problems}. Add them to "
        f"EconomicsFeatureExtractor._empty_features() (and compute them), or "
        f"rename the R declaration to the name the extractor already uses."
    )


# --- The behaviour the contract protects -----------------------------------

_AS_OF = datetime(2026, 8, 1, tzinfo=UTC)
_PAYROLLS_DIR = MODELS_DIR / "economics_bayesian_v3" / "bayesian" / "per_indicator" / "payrolls"


def _series(values: list[float], freq: str) -> pd.DataFrame:
    idx = pd.date_range(end=_AS_OF, periods=len(values), freq=freq, tz=UTC)
    return pd.DataFrame({"timestamp": idx, "value": values})


@pytest.fixture
def macro() -> dict[str, pd.DataFrame]:
    """Plausible FRED levels — the units both R training and Python serving read."""
    return {
        "UNRATE": _series([4.0, 4.1, 4.1, 4.2, 4.1], "MS"),
        "ICSA": _series([215.0 + i for i in range(20)], "W"),
        "PAYEMS": _series([159000.0, 159150.0, 159300.0], "MS"),
        "MANEMP": _series([12700.0, 12695.0, 12690.0], "MS"),
        "IPMAN": _series([99.5, 99.8, 100.1], "MS"),
        "BAMLH0A0HYM2": _series([3.0, 3.1, 3.05], "D"),
        "VIXCLS": _series([17.0, 17.5, 17.2], "D"),
        "DTWEXBGS": _series([120.0, 120.5, 120.2], "D"),
    }


@pytest.fixture
def extracted(macro) -> dict[str, float]:
    from sibyl.domains.economics.features import EconomicsFeatureExtractor

    return EconomicsFeatureExtractor().extract(macro=macro, as_of=_AS_OF)


def test_unemployment_level_is_the_same_quantity_as_prior_unemployment(extracted):
    """``unemployment_level`` is the PAYROLLS artifact's name for latest UNRATE.

    ``train_economics_payrolls.R`` computes it as ``latest_value(UNRATE, d)``,
    which is exactly what the extractor already did under the other name. If
    these ever diverge, the alias has stopped being an alias.
    """
    assert extracted["unemployment_level"] == extracted["prior_unemployment"] == 4.1


def test_icsa_level_is_not_an_alias_of_icsa_4wk_avg(extracted):
    """``icsa_level`` is a trailing-QUARTER mean, not the 4-week one.

    ``train_economics_gdp.R``'s ``quarterly_avg`` averages ~13 weekly prints;
    ``icsa_4wk_avg`` averages 4. Wiring the GDP model to the 4-week statistic
    would feed it a quantity it was never fit on — the failure mode this whole
    contract exists to prevent, re-introduced as a "fix".
    """
    assert extracted["icsa_level"] == pytest.approx(228.0)
    assert extracted["icsa_4wk_avg"] == pytest.approx(232.5)
    assert extracted["icsa_level"] != extracted["icsa_4wk_avg"]


def test_payrolls_expert_prices_a_sane_strike_ladder(extracted):
    """The production symptom: every strike at 0.98 with maximum confidence.

    With ``unemployment_level`` absent the expert either substituted 0.0 —
    deleting a ~-1965 contribution and pushing mu to ~+1936K, which saturates
    every strike at the clamp ceiling — or (post-``_require_declared_features``)
    raised and abstained entirely. This binds the repaired behaviour: a finite
    mu in a plausible range, and a ladder that actually *discriminates* between
    strikes instead of pinning them all at the ceiling.
    """
    from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert

    expert = EconomicsBayesianExpert.load(_PAYROLLS_DIR)
    mu, sigma = expert.predict_distribution(extracted, expert.feature_names)

    # Monthly payrolls change, thousands. The bug produced +1936K.
    assert -500.0 < mu < 500.0, f"mu={mu}K is not a plausible monthly payrolls change"
    assert sigma > 0

    ladder = [
        expert.predict_bracket(extracted, expert.feature_names, lower=k)
        for k in (0.0, 50.0, 100.0, 150.0)
    ]
    assert all(a > b for a, b in zip(ladder, ladder[1:])), (
        f"P(>k) must fall as k rises; got {ladder}"
    )
    assert max(ladder) < 0.98, (
        f"every strike is pinned at the clamp ceiling ({ladder}) — the "
        f"saturation signature of a deleted feature contribution"
    )


def test_feature_names_matches_what_extract_actually_returns(extracted):
    """``feature_names()`` and ``extract()`` must describe the same surface.

    The guards above compare artifacts against ``feature_names()``, but the
    expert is fed ``extract()``. Those are two different code paths — the
    canonical list in ``_empty_features`` and the per-group default dicts —
    and each feature is declared in BOTH. Mutation testing found that either
    declaration alone keeps ``extract()`` correct, which is good redundancy but
    means a half-finished edit leaves the two surfaces disagreeing and the
    drift guard auditing a list nobody serves. Bind them.
    """
    from sibyl.domains.economics.features import EconomicsFeatureExtractor

    declared = set(EconomicsFeatureExtractor().feature_names())
    assert declared == set(extracted), (
        f"declared-but-not-extracted={sorted(declared - set(extracted))}, "
        f"extracted-but-not-declared={sorted(set(extracted) - declared)}"
    )
