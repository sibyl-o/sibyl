"""workstream-4: the nightly-regime -> adjust_from_state live Kelly throttle.

Under SIBYL_REGIME_STATE_THROTTLE the directional executor overlays the nightly
macro/credit/VIX regime onto the per-signal HMM Kelly throttle, so a crisis
macro regime shrinks position size. Off by default -> byte-identical.
"""

from __future__ import annotations

import json

from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy


def _strategy() -> DirectionalStrategy:
    return DirectionalStrategy(
        config=DirectionalConfig(
            bankroll_cents=100_000,
            kelly_fraction_cap=0.25,
            use_meta_labeling=False,
            use_regime_tactics=True,
            regime_kelly_caps=None,  # isolate from absolute caps
            max_contracts_per_signal=10_000,
        )
    )


def _write_nightly(tmp_path, **fields) -> None:
    d = tmp_path / "regime"
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps(fields))


def _qty(strat) -> int:
    return strat._compute_quantity(
        model_prob=0.80, price_cents=50, meta_prob=1.0, full_output={"hmm_regime": 1}
    )


def test_throttle_on_shrinks_size_in_crisis(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    _write_nightly(tmp_path, hmm_regime=1, macro_regime=3)  # neutral HMM + crisis macro

    monkeypatch.delenv("SIBYL_REGIME_STATE_THROTTLE", raising=False)
    q_off = _qty(_strategy())

    monkeypatch.setenv("SIBYL_REGIME_STATE_THROTTLE", "1")
    q_on = _qty(_strategy())

    # macro_regime==3 -> Kelly x0.5 via adjust_from_state -> smaller position.
    assert q_off > 0
    assert q_on < q_off


def test_throttle_on_without_snapshot_is_noop(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))  # no state.json written
    monkeypatch.setenv("SIBYL_REGIME_STATE_THROTTLE", "1")
    q_on = _qty(_strategy())

    monkeypatch.delenv("SIBYL_REGIME_STATE_THROTTLE", raising=False)
    q_off = _qty(_strategy())

    assert q_on == q_off  # no nightly snapshot -> per-signal adjust() path unchanged
