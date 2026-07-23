from sibyl.domains.crypto.density_v18 import V18Density, density_source_for, studentt_p_above
from sibyl.domains.crypto.event_ladder import lognormal_p_above


def test_studentt_p_above_monotone_and_heavier_tailed():
    spot, vol, tte = 60_000.0, 0.6, 1.0 / 365  # daily
    st = studentt_p_above(spot, vol, tte, c=0.7, nu=3.0)
    ln = lognormal_p_above(spot, vol, tte)
    # survival: ~1 far below spot, ~0 far above, 0.5 at spot, strictly decreasing
    assert st(spot * 0.5) > 0.99 and st(spot * 2.0) < 0.01
    assert abs(st(spot) - 0.5) < 0.02
    ks = [spot * m for m in (0.9, 0.95, 1.0, 1.05, 1.1)]
    ps = [st(k) for k in ks]
    assert all(ps[i] > ps[i + 1] for i in range(len(ps) - 1))
    # heavier tail: far OTM strike gets MORE mass than the thin-tailed lognormal
    far = spot * 1.20
    assert st(far) > ln(far)


def test_density_source_selects_studentt_when_present_else_lognormal():
    v18 = {"BTC": V18Density(loc=0.0, c=0.7, nu=3.0)}
    src_btc = density_source_for("BTC", spot=60_000.0, vol=0.6, tte=1 / 365, v18=v18)
    src_eth = density_source_for("ETH", spot=3_000.0, vol=0.8, tte=1 / 365, v18=v18)  # not in v18
    ln_eth = lognormal_p_above(3_000.0, 0.8, 1 / 365)
    # ETH falls back to lognormal (identical), BTC uses studentt (differs at the tail)
    assert abs(src_eth(3_300.0) - ln_eth(3_300.0)) < 1e-12
    assert src_btc(72_000.0) != lognormal_p_above(60_000.0, 0.6, 1 / 365)(72_000.0)
