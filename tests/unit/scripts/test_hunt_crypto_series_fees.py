"""scripts/hunt/crypto_series_fees.py: the card build's read of the venue's fee terms (tau
2026-10-29). No network: the getter is injected, or ``urllib`` is faked; the bodies are the
venue's own shapes (``GET /series/<S>`` and ``/series/fee_changes`` as read 2026-10-29)."""

from __future__ import annotations

import importlib.util
import io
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
B = sf.PROD_BASE_URL

SERIES = {
    "KXBTC": {"series": {"ticker": "KXBTC", "frequency": "hourly", "fee_type": "quadratic",
                         "fee_multiplier": 1, "last_updated_ts": "2026-10-21T18:20:53.72692Z"}},
    "KXETH": {"series": {"ticker": "KXETH", "frequency": "hourly", "fee_type": "quadratic",
                         "fee_multiplier": 1, "last_updated_ts": "2026-10-21T18:21:09.210479Z"}},
}  # fmt: skip


def _bodies(**over: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for t, body in SERIES.items():
        out[f"{B}/series/{t}"] = body
        out[f"{B}/series/fee_changes?series_ticker={t}&show_historical=true"] = {
            "series_fee_change_arr": []
        }
    out.update(over)
    return out


class Venue:
    def __init__(self, bodies: dict[str, Any] | None = None, fail: Exception | None = None):
        self.bodies, self.fail, self.urls = bodies or _bodies(), fail, []

    def __call__(self, url: str) -> Any:
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        return self.bodies[url]


def test_both_reads_per_series_paced_and_the_card_accepts_the_whole_file() -> None:
    venue, slept = Venue(), []
    got = sf.fetch(venue, sleep=slept.append)
    assert venue.urls == [
        f"{B}/series/KXBTC", f"{B}/series/fee_changes?series_ticker=KXBTC&show_historical=true",
        f"{B}/series/KXETH", f"{B}/series/fee_changes?series_ticker=KXETH&show_historical=true",
    ]  # fmt: skip
    assert slept == [sf.PACE_S] * 3
    assert set(got["series"]["KXBTC"]) == set(sf.KEEP) and got["fee_changes"]["KXETH"] == []
    assert hp._parse_ts(got["retrieved_at"]) is not None  # the card's own timestamp form
    as_of = got["retrieved_at"][:19] + "Z"
    assert hp.crypto_fee_problems(got, as_of) == []


@pytest.mark.parametrize(
    "bad",
    [{f"{B}/series/KXETH": {"series": {**SERIES["KXETH"]["series"], "ticker": "KXSOL"}}},
     {f"{B}/series/KXBTC": {"error": "x"}},
     {f"{B}/series/fee_changes?series_ticker=KXBTC&show_historical=true": {"x": []}},
     {f"{B}/series/fee_changes?series_ticker=KXETH&show_historical=true":
      {"series_fee_change_arr": [{"series_ticker": "KXBTC"}]}}],
)  # fmt: skip
def test_a_body_that_is_not_the_series_or_its_history_refuses(tmp_path: Path, bad) -> None:
    with pytest.raises(sf.FetchRefused):
        sf.fetch(Venue(_bodies(**bad)), sleep=lambda s: None)
    out = tmp_path / "fees.json"
    assert sf.main(["--out", str(out)], get=Venue(_bodies(**bad))) == 1
    assert not out.exists() and not list(tmp_path.iterdir())


def _raises(exc: BaseException) -> Any:
    def opener(*a: Any, **k: Any) -> Any:
        raise exc

    return opener


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, url: str) -> None:
        super().__init__(body)
        self._url = url

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: Any) -> None:
        self.close()


@pytest.mark.parametrize(
    ("exc", "why"),
    [(urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None), "HTTP 429"),  # type: ignore[arg-type]
     (urllib.error.URLError("dns down"), "URLError"),
     (TimeoutError("timed out"), "TimeoutError"),
     (ConnectionResetError("reset"), "ConnectionResetError")],
)  # fmt: skip
def test_every_transport_failure_is_a_refusal(monkeypatch, exc, why: str) -> None:
    monkeypatch.setattr(sf._OPENER, "open", _raises(exc))
    with pytest.raises(sf.FetchRefused, match=why):
        sf._get(f"{B}/series/KXBTC")


def test_a_body_that_is_not_json_is_a_refusal(monkeypatch) -> None:
    url = f"{B}/series/KXBTC"
    monkeypatch.setattr(sf._OPENER, "open", lambda req, timeout: _Resp(b"<html>", url))
    with pytest.raises(sf.FetchRefused, match="not JSON"):
        sf._get(url)


def test_an_answer_from_another_url_is_a_refusal(monkeypatch) -> None:
    url = f"{B}/series/KXBTC"
    monkeypatch.setattr(sf._OPENER, "open",
                        lambda req, timeout: _Resp(b"{}", "https://evil.example/series/KXBTC"))  # fmt: skip
    with pytest.raises(sf.FetchRefused, match="answered from"):
        sf._get(url)


def test_a_redirect_is_refused_not_followed() -> None:
    import urllib.request

    handler = sf._NoRedirect()
    req = urllib.request.Request(f"{B}/series/KXBTC")
    with pytest.raises(sf.FetchRefused, match="redirected"):
        handler.redirect_request(req, None, 302, "Found", {}, "https://elsewhere.example/x")
    assert any(isinstance(h, sf._NoRedirect) for h in sf._OPENER.handlers)


def test_main_writes_the_whole_read_atomically_and_never_overwrites(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sf.time, "sleep", lambda s: None)
    out = tmp_path / "fees.json"
    assert sf.main(["--out", str(out)], get=Venue()) == 0
    got = json.loads(out.read_text())
    assert set(got) == {"retrieved_at", "series", "fee_changes"}
    assert [p.name for p in tmp_path.iterdir()] == ["fees.json"]  # no temp file left
    assert sf.main(["--out", str(out)], get=Venue()) == 2


def test_a_file_that_appears_during_the_write_is_never_overwritten(tmp_path: Path) -> None:
    out = tmp_path / "fees.json"
    out.write_text("theirs")
    with pytest.raises(FileExistsError):
        sf.write_new(out, {"x": 1})
    assert out.read_text() == "theirs" and [p.name for p in tmp_path.iterdir()] == ["fees.json"]
