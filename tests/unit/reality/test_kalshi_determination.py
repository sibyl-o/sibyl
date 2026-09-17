"""The decode path transcribes; it never interprets (ADR-031 §1.0).

Every test here is about ONE property: what the venue sent is what gets stored. A
decode path that folds case, maps ``yes``/``no`` onto a boolean, drops
non-finalized markets or coerces a stray type has started computing, and a computed
column cannot be a second record.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.reality.kalshi_determination import (
    ATTACHMENT_CONFIRMED,
    ATTACHMENT_UNVERIFIABLE,
    VenueDetermination,
    fetch_determination,
    fetch_determinations,
)

FIXTURE = Path(__file__).parent / "fixtures" / "kxhighchi_26sep16.json"


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text())


class _Response:
    def __init__(self, status_code: int, payload: object = None, raises: bool = False):
        self.status_code = status_code
        self._payload = payload
        self._raises = raises

    def json(self):
        if self._raises:
            raise ValueError("not json")
        return self._payload


class _Client:
    """Minimal stand-in for ``httpx.Client``; records the URLs it was asked for."""

    def __init__(self, responses):
        self._responses = responses
        self.urls: list[str] = []

    def get(self, url):
        self.urls.append(url)
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _market(**fields) -> dict:
    return {"market": fields}


class TestTranscription:
    def test_result_status_and_ticker_are_copied_verbatim(self):
        client = _Client(
            [
                _Response(
                    200,
                    _market(ticker="KXHIGHCHI-26SEP16-T71", result="NO", status="Finalized"),
                )
            ]
        )
        det = fetch_determination(client, "KXHIGHCHI-26SEP16-T71")
        # NOT lowercased, NOT normalised, NOT mapped to a bool. The check refuses
        # anything that is not exactly "yes"/"no" — that reading lives downstream.
        assert det.venue_result == "NO"
        assert det.venue_status == "Finalized"
        assert det.venue_ticker == "KXHIGHCHI-26SEP16-T71"
        assert det.fetch_error is None
        assert det.http_status == 200

    def test_empty_result_is_preserved_and_distinguished_from_absent(self):
        # An unsettled market's `result` is the empty string. That is a real
        # answer ("no verdict yet") and must not collapse to the same value as a
        # field the venue never sent.
        present = fetch_determination(
            _Client([_Response(200, _market(ticker="T", result="", status="active"))]), "T"
        )
        absent = fetch_determination(
            _Client([_Response(200, _market(ticker="T", status="active"))]), "T"
        )
        assert present.venue_result == ""
        assert absent.venue_result is None
        assert present.venue_result != absent.venue_result

    def test_unfinalized_market_is_recorded_not_dropped(self):
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="T", result="", status="active"))]), "T"
        )
        assert det.venue_status == "active"
        assert det.fetch_error is None
        # Recorded, but not usable as evidence about an outcome.
        assert det.is_usable is False

    def test_non_string_field_is_flagged_never_coerced(self):
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="T", result=1, status="finalized"))]), "T"
        )
        assert det.venue_result is None
        assert det.fetch_error is not None
        assert "`result` is int" in det.fetch_error
        assert det.is_usable is False


class TestAttachment:
    def test_byte_identical_echo_is_confirmed(self):
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="KXHIGHCHI-26SEP16-T71", result="no"))]),
            "KXHIGHCHI-26SEP16-T71",
        )
        assert det.attachment == ATTACHMENT_CONFIRMED

    def test_different_echo_is_unverifiable_even_though_every_field_is_venue_sourced(self):
        # This is ADR-031's second defeat: every field comes from the venue and
        # the record is still about a DIFFERENT market.
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="KXHIGHCHI-26SEP16-T78", result="no"))]),
            "KXHIGHCHI-26SEP16-T71",
        )
        assert det.attachment == ATTACHMENT_UNVERIFIABLE
        assert det.is_usable is False

    def test_case_difference_is_not_confirmed(self):
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="kxhighchi-26sep16-t71", result="no"))]),
            "KXHIGHCHI-26SEP16-T71",
        )
        assert det.attachment == ATTACHMENT_UNVERIFIABLE

    def test_missing_echo_is_unverifiable(self):
        det = fetch_determination(_Client([_Response(200, _market(result="no"))]), "T")
        assert det.venue_ticker is None
        assert det.attachment == ATTACHMENT_UNVERIFIABLE


class TestFailureIsARow:
    def test_404_returns_a_determination_carrying_the_failure(self):
        det = fetch_determination(_Client([_Response(404)]), "T", max_retries=0)
        assert det.fetch_error == "HTTP 404"
        assert det.http_status == 404
        assert det.venue_result is None
        assert det.is_usable is False

    def test_network_exception_returns_a_determination(self):
        det = fetch_determination(
            _Client([RuntimeError("boom")]), "T", max_retries=0, throttle_s=0.0
        )
        assert det.fetch_error is not None
        assert "network error" in det.fetch_error

    def test_5xx_is_retried_then_recorded(self):
        client = _Client([_Response(503), _Response(503), _Response(503)])
        det = fetch_determination(client, "T", max_retries=2, throttle_s=0.0)
        assert len(client.urls) == 3
        assert det.fetch_error == "HTTP 503"

    def test_5xx_then_success_is_transcribed(self):
        client = _Client([_Response(503), _Response(200, _market(ticker="T", result="yes"))])
        det = fetch_determination(client, "T", max_retries=2, throttle_s=0.0)
        assert det.venue_result == "yes"
        assert det.fetch_error is None

    def test_404_is_not_retried(self):
        client = _Client([_Response(404)])
        fetch_determination(client, "T", max_retries=3, throttle_s=0.0)
        assert len(client.urls) == 1

    def test_undecodable_body_is_recorded(self):
        det = fetch_determination(_Client([_Response(200, raises=True)]), "T", max_retries=0)
        assert det.fetch_error is not None
        assert "undecodable body" in det.fetch_error

    def test_unbuildable_client_still_yields_one_row_per_ticker(self):
        # An unbuilt client must not turn into zero rows: zero rows reads exactly
        # like "nothing to capture", which is the silent-attrition failure.
        def _explode(_timeout):
            raise OSError("no network")

        out = list(fetch_determinations(["A", "B"], client_factory=_explode))
        assert [d.requested_ticker for d in out] == ["A", "B"]
        assert all(d.fetch_error and "client construction failed" in d.fetch_error for d in out)


class TestAgainstTheRealVenueResponse:
    """The committed fixture is a live capture, not a hand-written mock."""

    def test_fixture_markets_transcribe_to_the_venues_own_verdicts(self):
        markets = _fixture()["markets"]
        for ticker, entry in markets.items():
            client = _Client([_Response(200, {"market": dict(entry["market"])})])
            det = fetch_determination(client, ticker)
            assert det.venue_result == entry["market"]["result"]
            assert det.venue_status == entry["market"]["status"]
            assert det.attachment == ATTACHMENT_CONFIRMED
            assert det.is_usable is True

    def test_the_fixture_contains_both_arms_of_the_contrast(self):
        results = {e["market"]["result"] for e in _fixture()["markets"].values()}
        assert results == {"yes", "no"}


class TestIsUsable:
    def test_usable_requires_clean_fetch_confirmed_attachment_and_a_verdict(self):
        base = dict(
            requested_ticker="T",
            venue_ticker="T",
            venue_result="no",
            venue_status="finalized",
            fetched_at=datetime.now(UTC),
            source_url="u",
        )
        assert VenueDetermination(**base).is_usable is True
        assert VenueDetermination(**{**base, "fetch_error": "HTTP 500"}).is_usable is False
        assert VenueDetermination(**{**base, "venue_ticker": "OTHER"}).is_usable is False
        assert VenueDetermination(**{**base, "venue_result": ""}).is_usable is False
        assert VenueDetermination(**{**base, "venue_result": None}).is_usable is False
