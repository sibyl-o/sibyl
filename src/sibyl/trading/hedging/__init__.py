"""Cross-domain deep-hedger support: calibration, deploy gate, promotion, inference.

The OCaml ``Deep_hedger`` strategy (``ocaml/lib/trading/deep_hedger.ml``) is the
portfolio-Greek hedging *substrate*; ``DeepHedgeTrainer``
(``sibyl.domains.crypto.deep_hedge_trainer``) is the policy *trainer*. This
package is the cross-domain glue that ADR-006 introduces:

* :mod:`heston_calibrator` — seed per-underlying Heston parameters from the live
  SVI term structure instead of static presets.
* :mod:`hedger_gate` — ADR-005 §5 deploy gate (mirrors the crypto
  ``stacker_gate``): keeps learned weights out of production until ≥5 DL experts
  serve calibrated probabilities and the per-domain settlement signal is rich.
* :mod:`promote` — staging→production weight promotion, guarded by the gate.
* :mod:`policy_inference` — activation-aware NumPy forward pass over the JSON
  weights artifact, byte-parity with OCaml ``Nn_inference.forward_scalar``. Used
  by the Python futures host (``EquityIndexBetaHedge``).
"""

from __future__ import annotations

from sibyl.trading.hedging.hedger_gate import (
    HedgerGateDecision,
    env_bypass_set,
    evaluate_hedger_deploy_gate,
)
from sibyl.trading.hedging.heston_calibrator import HestonSeed, calibrate_heston_seed
from sibyl.trading.hedging.policy_inference import (
    HedgePolicyNet,
    Normalizer,
    load_normalizer,
    load_policy,
)
from sibyl.trading.hedging.promote import PromoteResult, promote_if_gated
from sibyl.trading.hedging.registry_sync import register_hedger_policy
from sibyl.trading.hedging.status import deep_hedger_status

__all__ = [
    "HedgePolicyNet",
    "HedgerGateDecision",
    "HestonSeed",
    "Normalizer",
    "PromoteResult",
    "calibrate_heston_seed",
    "deep_hedger_status",
    "env_bypass_set",
    "evaluate_hedger_deploy_gate",
    "load_normalizer",
    "load_policy",
    "promote_if_gated",
    "register_hedger_policy",
]
