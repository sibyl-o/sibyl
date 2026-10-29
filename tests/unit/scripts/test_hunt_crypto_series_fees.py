"""scripts/hunt/crypto_series_fees.py: the card build's one read of the venue's series objects
(tau 2026-10-29). No network: the getter is injected; the bodies are the venue's own shape
(``GET /series/<S>`` as read 2026-10-29, fee fields as returned)."""

from __future__ import annotations

import importlib.util
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt_packets as hp

REPO = Path(__file__).resolve().parents[3]


def _load() -> Any:
    name = "hunt_crypto_series_fees"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, REPO / "scripts/hunt/crypto_series_fees.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


sf = _load()

BODIES = {
    "KXBTC": {"series": {"ticker": "KXBTC", "frequency": "hourly", "fee_type": "quadratic",
                         "fee_multiplier": 1, "last_updated_ts": "2026-10-21T18:20:53.72692Z",
                         "contract_terms_url": "https://assets.kalshi.com/contract_terms/BTC.pdf"}},
    "KXETH": {"series": {"ticker": "KXETH", "frequency": "hourly", "fee_type": "quadratic",
                         "fee_multiplier": 1, "last_updated_ts": "2026-10-21T18:21:09.210479Z",
                         "contract_terms_url": "https://assets.kalshi.com/contract_terms/ETH.pdf"}},
}  # fmt: skip


class Venue:
    def __init__(self, bodies: dict[str, Any] = BODIES, status: int = 200) -> None:
        self.bodies, self.status, self.urls = bodies, status, []

    def __call__(self, url: str) -> Any:
        self.urls.append(url)
        if self.status != 200:
            raise sf.FetchRefused(f"{url}: HTTP {self.status}")
        return self.bodies[url.rsplit("/", 1)[1]]


def test_one_get_per_series_paced_and_the_card_accepts_what_it_read() -> None:
    venue, slept = Venue(), []
    got = sf.fetch(venue, sleep=slept.append)
    assert venue.urls == [f"{sf.PROD_BASE_URL}/series/KXBTC", f"{sf.PROD_BASE_URL}/series/KXETH"]
    assert slept == [sf.PACE_S]
    assert set(got["series"]["KXBTC"]) == set(sf.KEEP)
    assert hp.crypto_fee_problems(got["series"]) == []


def test_a_429_writes_nothing(tmp_path: Path) -> None:
    out = tmp_path / "fees.json"
    assert sf.main(["--out", str(out)], get=Venue(status=429)) == 1
    assert not out.exists()


def test_a_body_that_is_not_the_series_refuses(tmp_path: Path) -> None:
    wrong = {**BODIES, "KXETH": {"series": {**BODIES["KXETH"]["series"], "ticker": "KXSOL"}}}
    with pytest.raises(sf.FetchRefused):
        sf.fetch(Venue(wrong), sleep=lambda s: None)
    out = tmp_path / "fees.json"
    assert sf.main(["--out", str(out)], get=Venue({**BODIES, "KXBTC": {"error": "x"}})) == 1
    assert not out.exists()


def test_main_writes_the_read_and_never_overwrites(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sf.time, "sleep", lambda s: None)
    out = tmp_path / "fees.json"
    assert sf.main(["--out", str(out)], get=Venue()) == 0
    got = json.loads(out.read_text())
    assert got["series"]["KXETH"]["fee_multiplier"] == 1 and got["retrieved_at"]
    assert sf.main(["--out", str(out)], get=Venue()) == 2


def test_the_real_getter_maps_an_http_error_to_a_refusal(monkeypatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(sf.urllib.request, "urlopen", boom)
    with pytest.raises(sf.FetchRefused, match="HTTP 429"):
        sf._get("https://example.invalid/series/KXBTC")
