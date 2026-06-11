"""Loader tests for the brms sector-pooled alpha posterior (workstream-4)."""

from __future__ import annotations

import json

from sibyl.domains.equities.pooled_alpha import PooledAlphaPosterior


def _write(tmp_path, tickers):
    p = tmp_path / "pooled_alpha_posterior.json"
    p.write_text(json.dumps({"tickers": tickers}))
    return p


def test_missing_artifact_is_empty(tmp_path):
    post = PooledAlphaPosterior.load(tmp_path / "nope.json")
    assert len(post) == 0
    assert post.get("AAPL") is None  # no artifact → no tilt


def test_load_and_get(tmp_path):
    p = _write(tmp_path, {"AAPL": {"mean": 0.04, "sd": 0.01}})
    post = PooledAlphaPosterior.load(p)
    got = post.get("AAPL")
    assert got is not None
    mean, conf = got
    assert mean == 0.04
    assert 0.0 < conf <= 1.0


def test_narrow_posterior_is_more_confident_than_wide(tmp_path):
    p = _write(
        tmp_path,
        {
            "TIGHT": {"mean": 0.04, "sd": 0.005},  # far from 0 vs sd → confident
            "WIDE": {"mean": 0.04, "sd": 0.20},  # swamped by sd → not confident
        },
    )
    post = PooledAlphaPosterior.load(p)
    _, c_tight = post.get("TIGHT")
    _, c_wide = post.get("WIDE")
    assert c_tight > c_wide
    assert c_wide < 0.3  # a wide posterior barely tilts


def test_degenerate_entries_skipped(tmp_path):
    p = _write(
        tmp_path,
        {
            "OK": {"mean": 0.02, "sd": 0.01},
            "BADSD": {"mean": 0.02, "sd": 0.0},  # sd<=0 → None
            "MISSING": {"mean": 0.02},  # no sd → skipped at load
        },
    )
    post = PooledAlphaPosterior.load(p)
    assert post.get("OK") is not None
    assert post.get("BADSD") is None
    assert post.get("MISSING") is None
