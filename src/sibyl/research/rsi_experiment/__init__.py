"""The v1.1 RSI two-arm experiment — harness, null suite, and canary.

Implements the pre-registration frozen at PR #1767 (`docs/preregistration/
2026-08-07-rsi-kernel-v1.1.md`, §12/A4 final form). The same harness core runs
all three phases, differing only in generator and world:

  phase          generator            world                       spec
  -----          ---------            -----                       ----
  pipeline null  stochastic (jitter)  3 synthetic worlds          A3-3 as amended
  canary         REAL (LLM)           incumbent-generated         A4 R2, 640 proposals
  experiment     REAL (LLM)           real forward events         K=12 × H=12 × n_min=1500

Everything statistical is ported from the MEASURED calibration instruments
(`scripts/rsi_c3_freeze_gate.py`, `scripts/rsi_power.py` lineage), never
re-derived: the 11-leg gate, the sign-flip trend statistic, the OBF
boundaries. The experiment phase is BLOCKED until the null suite and canary
pass and the 2026-08-19 frozen look opens; nothing in this package touches a
production surface.
"""

from sibyl.research.rsi_experiment.gate import FrozenGate, GateVerdict, VerdictClass
from sibyl.research.rsi_experiment.state import (
    Arm,
    BlockResult,
    ExperimentConfig,
    ProposalSlot,
    SlotStatus,
)

__all__ = [
    "Arm",
    "BlockResult",
    "ExperimentConfig",
    "FrozenGate",
    "GateVerdict",
    "ProposalSlot",
    "SlotStatus",
    "VerdictClass",
]
