"""Tests for the crypto shadow-settlement poller (closes the cohort flywheel)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from sibyl.domains.crypto.settlement_poller import (
    NOT_FOUND,
    CryptoSettlementPoller,
)
from sibyl.exchanges.kalshi.client import ContractNotFoundError

# A contract that _parse_settlement_time resolves to 2026-05-29 17:00 ET.
SETTLED_BTC = "KXBTC-26MAY2917-B73500"
SETTLED_ETH = "KXETH-26MAY2917-B2080"
# now: well after those settle times, inside the fresh ~2-3d window.
NOW = datetime(2026, 5, 30, 12, 0, tzinfo=UTC)
# A contract settling far in the future (not settle-due).
FUTURE_BTC = "KXBTC-26DEC3117-B99000"


class _FakeClient:
    """get_contract returns an object with .result; raises 404 for unknown."""

    def __init__(self, results: dict[str, str | None]):
        # cid -> "yes"/"no"/None(pending); missing -> 404
        self._results = results
        self.calls: list[str] = []

    async def get_contract(self, contract_id: str):
        self.calls.append(contract_id)
        if contract_id not in self._results:
            raise ContractNotFoundError(contract_id)
        return SimpleNamespace(result=self._results[contract_id])


def _write_decisions(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _decision(cid: str, model_id: str, prob: float, *, ts="2026-05-29T16:00:00+00:00") -> dict:
    return {
        "contract_id": cid,
        "timestamp": ts,
        "decision": "approve",
        "confidence": 0.7,
        "suggested_quantity": 1,
        "signal": {"model_id": model_id, "model_prob": prob, "side": "yes", "quantity": 1},
    }


def test_build_row_carries_rolling_recal_fields():
    # The LIVE crypto outcome writer must propagate the rolling-recal shadow value +
    # loop-safety pre-rolling prob, or forward shadow validation + loop-safe refit
    # (which read validator_outcomes) can't see them. crypto v17 is the only emitter.
    decision = {
        "timestamp": "2026-06-18T00:00:00+00:00",
        "decision": "approve",
        "confidence": 0.5,
        "suggested_quantity": 0,
        "signal": {
            "model_id": "crypto_kan_v17",
            "model_prob": 0.5,
            "side": "yes",
            "quantity": 0,
            "calibrated_prob": 0.46,
            "rolling_adjusted_prob": 0.18,
            "rolling_recal_applied": True,
        },
    }
    row = CryptoSettlementPoller._build_row(
        decision, SETTLED_BTC, "crypto_kan_v17", "no", datetime(2026, 6, 18, tzinfo=UTC)
    )
    assert row["calibrated_prob"] == 0.46
    assert row["rolling_adjusted_prob"] == 0.18
    assert row["rolling_recal_applied"] is True


def test_build_row_omits_rolling_fields_when_absent():
    row = CryptoSettlementPoller._build_row(
        _decision(SETTLED_BTC, "crypto_kan_v17", 0.5),
        SETTLED_BTC,
        "crypto_kan_v17",
        "yes",
        datetime(2026, 6, 18, tzinfo=UTC),
    )
    assert "rolling_adjusted_prob" not in row
    assert "rolling_recal_applied" not in row
    assert "calibrated_prob" not in row


def _paths(tmp_path: Path):
    return (
        tmp_path / "decisions.jsonl",
        tmp_path / "outcomes.jsonl",
        tmp_path / "cache.jsonl",
    )


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def _poller(tmp_path, client, **kw):
    d, o, c = _paths(tmp_path)
    return CryptoSettlementPoller(
        client=client,
        decisions_path=d,
        outcomes_path=o,
        cache_path=c,
        now_fn=lambda: NOW,
        **kw,
    )


@pytest.mark.asyncio
async def test_fans_out_one_result_to_all_challengers(tmp_path):
    d, o, _ = _paths(tmp_path)
    _write_decisions(
        d,
        [
            _decision(SETTLED_BTC, "crypto_tft_v17", 0.6),
            _decision(SETTLED_BTC, "crypto_mamba_v17", 0.4),
            _decision(SETTLED_BTC, "crypto_kan_v17", 0.55),
        ],
    )
    poller = _poller(tmp_path, _FakeClient({SETTLED_BTC: "yes"}))
    res = await poller.poll_once()
    assert res.n_settled == 1
    assert res.n_outcomes_written == 3  # one per challenger
    rows = _read(o)
    assert {r["model_id"] for r in rows} == {
        "crypto_tft_v17",
        "crypto_mamba_v17",
        "crypto_kan_v17",
    }
    assert all(r["actual_outcome_yes"] is True for r in rows)
    assert all(r["contract_id"] == SETTLED_BTC for r in rows)
    # predicted probs preserved per challenger
    by_model = {r["model_id"]: r["signal_predicted_prob"] for r in rows}
    assert by_model["crypto_tft_v17"] == 0.6


@pytest.mark.asyncio
async def test_dedup_no_double_write(tmp_path):
    d, o, _ = _paths(tmp_path)
    _write_decisions(d, [_decision(SETTLED_BTC, "crypto_tft_v17", 0.6)])
    client = _FakeClient({SETTLED_BTC: "no"})
    poller = _poller(tmp_path, client)
    r1 = await poller.poll_once()
    r2 = await poller.poll_once()  # second pass must not re-write
    assert r1.n_outcomes_written == 1
    assert r2.n_outcomes_written == 0
    assert len(_read(o)) == 1


@pytest.mark.asyncio
async def test_latest_decision_prob_used(tmp_path):
    d, o, _ = _paths(tmp_path)
    _write_decisions(
        d,
        [
            _decision(SETTLED_BTC, "crypto_tft_v17", 0.50, ts="2026-05-29T10:00:00+00:00"),
            _decision(SETTLED_BTC, "crypto_tft_v17", 0.80, ts="2026-05-29T16:00:00+00:00"),
        ],
    )
    poller = _poller(tmp_path, _FakeClient({SETTLED_BTC: "yes"}))
    await poller.poll_once()
    rows = _read(o)
    assert len(rows) == 1
    assert rows[0]["signal_predicted_prob"] == 0.80  # latest wins


@pytest.mark.asyncio
async def test_settle_time_gate_skips_future(tmp_path):
    d, o, _ = _paths(tmp_path)
    _write_decisions(d, [_decision(FUTURE_BTC, "crypto_tft_v17", 0.6)])
    client = _FakeClient({FUTURE_BTC: "yes"})
    poller = _poller(tmp_path, client)
    res = await poller.poll_once()
    assert res.n_candidates == 0  # not settle-due
    assert client.calls == []  # never even queried Kalshi
    assert _read(o) == []


@pytest.mark.asyncio
async def test_aged_out_contract_skipped_without_kalshi_call(tmp_path):
    # A contract settled >max_settle_age ago has aged out of Kalshi's window;
    # the poller must skip it WITHOUT a get_contract call (no 404 churn).
    d, o, _ = _paths(tmp_path)
    ancient = "KXBTC-26MAY2017-B73500"  # settles 2026-05-20 17:00 ET (~10d before NOW)
    _write_decisions(d, [_decision(ancient, "crypto_tft_v17", 0.6)])
    client = _FakeClient({ancient: "yes"})  # would settle if queried
    poller = _poller(tmp_path, client, max_settle_age_days=5.0)
    res = await poller.poll_once()
    assert res.n_candidates == 0  # aged out → not even a candidate
    assert client.calls == []  # no Kalshi call
    assert _read(o) == []


@pytest.mark.asyncio
async def test_404_is_terminal(tmp_path):
    d, o, c = _paths(tmp_path)
    _write_decisions(d, [_decision(SETTLED_BTC, "crypto_tft_v17", 0.6)])
    poller = _poller(tmp_path, _FakeClient({}))  # 404 for everything
    res = await poller.poll_once()
    assert res.n_not_found == 1
    assert res.n_outcomes_written == 0
    # cached as terminal so a later pass doesn't re-query
    assert any(row["result"] == NOT_FOUND for row in _read(c))


@pytest.mark.asyncio
async def test_pending_result_retries_not_terminal(tmp_path):
    d, o, c = _paths(tmp_path)
    _write_decisions(d, [_decision(SETTLED_BTC, "crypto_tft_v17", 0.6)])
    poller = _poller(tmp_path, _FakeClient({SETTLED_BTC: None}))  # exists, not finalized
    res = await poller.poll_once()
    assert res.n_pending == 1
    assert res.n_outcomes_written == 0
    assert _read(o) == []
    assert _read(c) == []  # NOT cached — must retry next pass


@pytest.mark.asyncio
async def test_cache_avoids_refetch(tmp_path):
    d, o, c = _paths(tmp_path)
    _write_decisions(
        d,
        [
            _decision(SETTLED_BTC, "crypto_tft_v17", 0.6),
            _decision(SETTLED_BTC, "crypto_mamba_v17", 0.4),
        ],
    )
    # Pre-seed cache with the result; client would 404 if queried.
    c.write_text(json.dumps({"contract_id": SETTLED_BTC, "result": "yes"}) + "\n")
    client = _FakeClient({})  # any fetch → 404
    poller = _poller(tmp_path, client)
    res = await poller.poll_once()
    assert client.calls == []  # used cache, no live fetch
    assert res.n_outcomes_written == 2
    # rows sourced from the durable cache are tagged from_cache=True (freshness metric)
    assert all(row["from_cache"] is True for row in _read(o))


@pytest.mark.asyncio
async def test_multi_asset_and_mixed(tmp_path):
    d, o, _ = _paths(tmp_path)
    _write_decisions(
        d,
        [
            _decision(SETTLED_BTC, "crypto_tft_v17", 0.6),
            _decision(SETTLED_ETH, "crypto_tft_v17", 0.3),
            _decision(FUTURE_BTC, "crypto_tft_v17", 0.7),  # not due → skipped
        ],
    )
    client = _FakeClient({SETTLED_BTC: "yes", SETTLED_ETH: "no"})
    poller = _poller(tmp_path, client)
    res = await poller.poll_once()
    assert res.n_settled == 2
    rows = _read(o)
    outcomes = {r["contract_id"]: r["actual_outcome_yes"] for r in rows}
    assert outcomes == {SETTLED_BTC: True, SETTLED_ETH: False}


@pytest.mark.asyncio
async def test_non_crypto_rows_ignored(tmp_path):
    d, o, _ = _paths(tmp_path)
    _write_decisions(
        d,
        [
            {
                "contract_id": "KXNHLGAME-26MAY29-TOR",
                "timestamp": "2026-05-29T16:00:00+00:00",
                "signal": {"model_id": "nhl_v1", "model_prob": 0.6, "side": "yes"},
            }
        ],
    )
    poller = _poller(tmp_path, _FakeClient({}))
    res = await poller.poll_once()
    assert res.n_candidates == 0
    assert _read(o) == []
