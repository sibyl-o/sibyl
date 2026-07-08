"""Phase-5 W1-F: structured kill criteria — pure evaluator, observe-only."""

from sibyl.trading.sleeves.kill_criteria import KillVerdict, evaluate_kill
from sibyl.trading.sleeves.manifest import ManifestRow


def _row(**kw) -> ManifestRow:
    base = dict(
        name="dispersion",
        runner="ocaml",
        domain="options",
        status="active",
        thesis="t",
        benchmark="b",
        cost_model="c",
        min_sample=30,
        kill_criteria="PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base",
        reason="",
        psr_floor=0.2,
        kill_min_obs=60,
        max_drawdown_pct=20.0,
    )
    base.update(kw)
    return ManifestRow(**base)


def test_drawdown_from_the_base_triggers():
    # fell to 790_000 from the $10k start: dd = 210_000 = 21% of base > 20%
    v = evaluate_kill(_row(), [1_000_000, 900_000, 790_000], psr=None, n_obs=2)
    assert v.kill_recommended is True
    assert any("drawdown" in r for r in v.reasons)
    assert v.drawdown_cents == 210_000


def test_drawdown_is_peak_to_trough_base_denominated():
    # ran up to 1_300_000 then fell to 1_090_000: dd = 210_000 = 21% of the
    # $10k BASE (the prose's denominator), even though NAV never went below par.
    v = evaluate_kill(_row(), [1_000_000, 1_300_000, 1_090_000], psr=None, n_obs=2)
    assert v.kill_recommended is True
    assert v.drawdown_cents == 210_000


def test_drawdown_under_threshold_does_not_trigger():
    v = evaluate_kill(_row(), [1_000_000, 850_000], psr=None, n_obs=1)  # 15% < 20%
    assert v.kill_recommended is False and v.reasons == []


def test_psr_floor_applies_only_after_kill_min_obs():
    assert evaluate_kill(_row(), [1_000_000], psr=0.1, n_obs=59).kill_recommended is False
    v = evaluate_kill(_row(), [1_000_000], psr=0.1, n_obs=60)
    assert v.kill_recommended is True
    assert any("PSR" in r for r in v.reasons)


def test_psr_none_never_triggers_the_floor():
    assert evaluate_kill(_row(), [1_000_000], psr=None, n_obs=200).kill_recommended is False


def test_absent_typed_fields_never_kill():
    row = _row(psr_floor=None, kill_min_obs=None, max_drawdown_pct=None)
    v = evaluate_kill(row, [1_000_000, 100_000], psr=0.01, n_obs=500)
    assert v.kill_recommended is False  # untyped rows are prose-only — no evaluation


def test_no_drawdown_field_skips_drawdown_only():
    # vrp_harvest_paper shape: PSR clause typed, drawdown clause never pre-registered.
    row = _row(max_drawdown_pct=None)
    assert evaluate_kill(row, [1_000_000, 100_000], psr=None, n_obs=10).kill_recommended is False
    assert evaluate_kill(row, [1_000_000, 100_000], psr=0.1, n_obs=60).kill_recommended is True


def test_verdict_is_a_record_not_an_action():
    v = evaluate_kill(_row(), [1_000_000, 700_000], psr=0.1, n_obs=90)
    assert isinstance(v, KillVerdict)
    assert v.kill_recommended is True and len(v.reasons) == 2  # both clauses tripped
    assert v.n_obs == 90 and v.psr == 0.1
