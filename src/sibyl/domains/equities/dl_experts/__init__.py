"""Deep-learning expert trainers for equities cross-sectional prediction.

Stage 3 of the autonomous-flywheel plan. Each expert is trained against
21d forward returns (regression head, MSE loss) and writes a checkpoint to
``models/equities_v8d/<expert>/``. The :class:`EquitiesDLStacker` (in
``equities/dl_stacker.py``) aggregates expert predictions + the v7
LambdaRank score via rolling rank-IC.

Architecture is ported from the crypto DL experts but with two changes:
the head is a linear scalar (no sigmoid) and the loss is MSE on continuous
forward returns (not BCE on binary up/down). See ADR-005 §4.
"""

from sibyl.domains.equities.dl_experts._shared import (
    EquitiesDLExpertConfig,
    build_cross_sectional_sequences,
    compute_forward_return_labels,
    load_expert_checkpoint,
    save_expert_checkpoint,
    temporal_train_val_split,
)

__all__ = [
    "EquitiesDLExpertConfig",
    "build_cross_sectional_sequences",
    "compute_forward_return_labels",
    "load_expert_checkpoint",
    "save_expert_checkpoint",
    "temporal_train_val_split",
]
