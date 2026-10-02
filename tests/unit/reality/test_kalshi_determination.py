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

import pytest

from sibyl.reality.kalshi_determination import (
    ATTACHMENT_CONFIRMED,
    ATTACHMENT_UNVERIFIABLE,
    VenueDetermination,
    fetch_determination,
    fetch_determinations,
)

FIXTURE = Path(__file__).parent / "fixtures" / "kxhighchi_26sep16.json"
CRYPTO_FIXTURE = Path(__file__).parent / "fixtures" / "kxbtc_26aug2909.json"


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text())


def _crypto_fixture() -> dict:
    return json.loads(CRYPTO_FIXTURE.read_text())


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


class TestExpirationValue:
    """The venue's own settlement scalar, transcribed like everything else here.

    Kalshi publishes ``expiration_value`` on a finalized market — the number it says
    it settled on. It is the reason crypto can be scored at all without inventing a
    price history, so the tests below pin the ONE property that makes it usable as
    evidence: it is the venue's string, not a number we computed from it.
    """

    def test_the_scalar_is_copied_verbatim_as_a_string(self):
        det = fetch_determination(
            _Client(
                [
                    _Response(
                        200,
                        _market(
                            ticker="KXBTC-26AUG2909-B69750",
                            result="no",
                            status="finalized",
                            expiration_value="77583.15",
                        ),
                    )
                ]
            ),
            "KXBTC-26AUG2909-B69750",
        )
        # A STRING, byte-identical. `float("77583.15")` would be a number we
        # computed; this column's whole claim is that it holds the venue's bytes.
        assert det.venue_expiration_value == "77583.15"
        assert isinstance(det.venue_expiration_value, str)

    def test_the_settlement_value_is_copied_verbatim(self):
        # #2393: KXHIGHMIA-26APR11-B80.5 settled result='scalar' at '0.9900' (archive,
        # 2026-09-27). The venue's bytes, never a float, and the verdict stays usable.
        det = fetch_determination(
            _Client(
                [
                    _Response(
                        200,
                        _market(
                            ticker="T", result="scalar", status="finalized",
                            expiration_value="", settlement_value_dollars="0.9900",
                        ),
                    )
                ]
            ),
            "T",
        )  # fmt: skip
        assert det.venue_settlement_value == "0.9900"
        assert (det.venue_result, det.is_usable) == ("scalar", True)

    def test_a_non_string_settlement_value_is_dropped_and_named_never_fatal(self):
        det = fetch_determination(
            _Client(
                [_Response(200, _market(ticker="T", result="no", settlement_value_dollars=0.0))]
            ),
            "T",
        )
        assert det.venue_settlement_value is None
        assert det.is_usable and "settlement_value_dollars" in (det.scalar_anomaly or "")

    def test_trailing_zeros_survive(self):
        # The venue sent "75.00" for KXHIGHCHI-26SEP16-T78 (live probe 2026-09-20).
        # Any parse-and-reformat round trip loses the second decimal; this pins that
        # no such round trip happens.
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="T", result="no", expiration_value="75.00"))]),
            "T",
        )
        assert det.venue_expiration_value == "75.00"

    def test_empty_scalar_is_preserved_and_distinguished_from_absent(self):
        # An unsettled market sends "" here, exactly as it does for `result`
        # (live probe of three `status='active'` markets, 2026-09-20).
        present = fetch_determination(
            _Client([_Response(200, _market(ticker="T", status="active", expiration_value=""))]),
            "T",
        )
        absent = fetch_determination(
            _Client([_Response(200, _market(ticker="T", status="active"))]), "T"
        )
        assert present.venue_expiration_value == ""
        assert absent.venue_expiration_value is None
        assert present.venue_expiration_value != absent.venue_expiration_value

    def test_a_numeric_scalar_is_flagged_never_coerced(self):
        # If Kalshi ever ships a JSON number here, it is left NULL and named —
        # the same rule the other three fields follow.
        det = fetch_determination(
            _Client(
                [
                    _Response(
                        200,
                        _market(
                            ticker="T", result="no", status="finalized", expiration_value=77583.15
                        ),
                    )
                ]
            ),
            "T",
        )
        assert det.venue_expiration_value is None
        # Named on a SIDE CHANNEL, not in `fetch_error`. Routing it there made
        # `is_usable` False and discarded a perfectly good verdict over a field
        # nothing reads — the exact thing this module's docstring forbids, and it
        # shipped anyway until a review round measured it (2026-09-20).
        assert det.scalar_anomaly is not None
        assert "`expiration_value` is float" in det.scalar_anomaly
        assert det.fetch_error is None
        assert det.is_usable is True, "a type change in the scalar destroyed the verdict"
        assert det.venue_result == "no"

    def test_the_scalars_own_formatting_survives_not_just_two_decimals(self):
        # Review round 2026-09-20 named a surviving mutation: `f"{float(value):.2f}"`
        # in `_transcribe`. Both observed venue formats — "77583.15" and "75.00" —
        # are FIXED POINTS of that reformat, so every test in the suite stayed green
        # while the writer had started parsing. The suite had frozen two samples and
        # mistaken them for verbatim-ness.
        #
        # A scalar with any other decimal count is what tells them apart.
        # The first four kill the ARITHMETIC normalizers: "75" kills every fixed-decimal
        # reformat, "77583.150" kills trailing-zero strippers and every float round trip.
        # They do NOT kill STRUCTURAL ones — `.strip()`, `.casefold()`, NFC — because all
        # four are fixed points of those too. The last three exist for that family, which
        # is the "helpful cleanup" a future editor adds without thinking of it as a parse.
        for sent in ("1234.5", "75", "0.1", "77583.150", " 75.00", "1e2", "075.00"):
            det = fetch_determination(
                _Client([_Response(200, _market(ticker="T", result="no", expiration_value=sent))]),
                "T",
            )
            assert det.venue_expiration_value == sent, (
                f"the venue sent {sent!r} and we stored "
                f"{det.venue_expiration_value!r} — the writer is parsing"
            )

    def test_the_scalar_anomaly_is_logged_because_nothing_else_records_it(self, caplog):
        # The anomaly is deliberately NOT persisted (070 stores the scalar, not the story
        # of its absence), which makes this WARNING the only trace that survives the
        # function. An unpinned log line is a claim, not a property — deleting the call
        # passed every other test in this file.
        with caplog.at_level("WARNING", logger="sibyl.reality.kalshi_determination"):
            fetch_determination(
                _Client(
                    [_Response(200, _market(ticker="KXT", result="no", expiration_value=77583.15))]
                ),
                "KXT",
            )
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert warnings, "the only trace of a refused scalar was not logged"
        message = warnings[0].getMessage()
        assert "KXT" in message and "expiration_value" in message

    @pytest.mark.parametrize("key", ["ticker", "result", "status"])
    def test_a_type_error_in_a_USABILITY_key_still_destroys_the_capture(self, key):
        # The other side of the split: a non-string in a usability key must still poison
        # `fetch_error`, or the fix above bought silence rather than precision.
        #
        # Parametrized over all three, but they are NOT equivalent. `ticker` and `result`
        # have independent backstops — a non-string ticker cannot echo the request, so
        # `attachment` is `unverifiable`; a non-string result fails `bool(venue_result)`.
        # `status` has none: `is_usable` never reads it. So `status` is the ONE key where
        # mis-routing manufactures a capture that looks clean and carries a garbled status,
        # and the other two are here to pin CHANNEL ATTRIBUTION rather than the outcome.
        market = {"ticker": "T", "result": "no", "status": "finalized"}
        market[key] = 5
        det = fetch_determination(_Client([_Response(200, {"market": market})]), "T")
        assert det.fetch_error is not None, f"a non-string {key} did not reach fetch_error"
        assert f"`{key}` is int" in det.fetch_error
        assert det.is_usable is False
        assert det.scalar_anomaly is None, f"{key} was routed to the non-fatal channel"

    def test_a_failed_fetch_carries_a_null_scalar(self):
        # A 404 from the live endpoint AND the archive: the venue publishes it nowhere.
        det = fetch_determination(_Client([_Response(404), _Response(404)]), "T")
        assert det.venue_expiration_value is None
        assert det.fetch_error == "HTTP 404"

    def test_a_missing_scalar_does_not_make_a_verdict_unusable(self):
        # Usability is a claim about the VERDICT. A market that settles with no
        # scalar still tells us how it settled, and dropping that capture would
        # lose the venue's genuine verdict over a field nothing reads yet.
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="T", result="no", status="finalized"))]), "T"
        )
        assert det.venue_expiration_value is None
        assert det.is_usable is True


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
        # Live 404, then the archive's 404 too (a live 404 alone now asks the archive).
        det = fetch_determination(_Client([_Response(404), _Response(404)]), "T", max_retries=0)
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
        """Not retried on either endpoint: one ask of the live one, then one of the
        archive (which a live 404 sends it to)."""
        client = _Client([_Response(404), _Response(404)])
        fetch_determination(client, "T", max_retries=3, throttle_s=0.0)
        assert len(client.urls) == 2
        assert "/historical/" not in client.urls[0] and "/historical/" in client.urls[1]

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


class TestAgainstARealCryptoPartition:
    """A live capture of four brackets from one SETTLED crypto event.

    ``KXBTC-26AUG2909``: 188 brackets, every one of them ``finalized``, every one
    carrying ``expiration_value='77583.15'``, and exactly one — ``B77550``,
    ``[77500, 77599.99]`` — settled ``yes``. Captured 2026-09-20; the four kept here
    are the two tails, the single YES bracket, and its lower neighbour.
    """

    def test_every_bracket_transcribes_the_venues_verdict_and_scalar(self):
        for ticker, entry in _crypto_fixture()["markets"].items():
            client = _Client([_Response(200, {"market": dict(entry["market"])})])
            det = fetch_determination(client, ticker)
            assert det.venue_result == entry["market"]["result"]
            assert det.venue_status == entry["market"]["status"]
            assert det.venue_expiration_value == entry["market"]["expiration_value"]
            assert det.attachment == ATTACHMENT_CONFIRMED
            assert det.is_usable is True

    def test_the_fixture_contains_both_arms_of_the_partition(self):
        results = {e["market"]["result"] for e in _crypto_fixture()["markets"].values()}
        assert results == {"yes", "no"}

    def test_one_scalar_per_event_not_one_per_bracket(self):
        # Every bracket of the partition reports the SAME number — the venue is
        # publishing the event's settlement value, not a per-contract artefact.
        # This is what makes the column a scoreable scalar rather than 188 of them.
        scalars = {e["market"]["expiration_value"] for e in _crypto_fixture()["markets"].values()}
        assert scalars == {"77583.15"}

    def test_the_transcribed_scalar_identifies_the_winning_bracket(self):
        # NOT a property of the decode path — `fetch_determination` compares nothing
        # to a strike, and this test does its own arithmetic. It is here to show the
        # captured bytes actually support the reading a later step will build on:
        # the one bracket whose [floor, cap] contains the scalar is the one the venue
        # settled YES. If that failed, the column would be the wrong number.
        markets = [e["market"] for e in _crypto_fixture()["markets"].values()]
        yes = [m for m in markets if m["result"] == "yes"]
        assert len(yes) == 1
        scalar = float(yes[0]["expiration_value"])
        assert float(yes[0]["floor_strike"]) <= scalar <= float(yes[0]["cap_strike"])
        for m in markets:
            if m["result"] == "yes":
                continue
            floor, cap = m.get("floor_strike"), m.get("cap_strike")
            below = cap is not None and scalar > float(cap)
            above = floor is not None and scalar < float(floor)
            assert below or above, f"{m['ticker']} settled NO but its range contains {scalar}"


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


# ── the archive fallback (2026-09-30 errata; tau's follow-up to #2421) ────────────────
#
# A settled market leaves the LIVE endpoint (HTTP 404) weeks after it settles; the venue
# keeps its final state in /trade-api/v2/historical/markets. On a live 404 the fetcher
# asks the archive and decodes the answer through the SAME transcription. Pinned on the
# venue's own bytes: R4's committed KXHIGHMIA-26APR11 fixture holds the live 404 and the
# archive record of the SAME ticker (B80.5), each with its URL and sha256.

R4_APR11 = Path(__file__).parent / "fixtures" / "kxhighmia_26apr11.json"
APR11_TICKER = "KXHIGHMIA-26APR11-B80.5"


def _apr11(role: str) -> dict:
    return json.loads(R4_APR11.read_text())["responses"][role]


class TestArchiveFallback:
    def test_the_fixture_is_the_venues_404_then_archive_pair(self):
        live, archive = _apr11("live_ticker"), _apr11("archive_ticker")
        assert (live["http_status"], archive["http_status"]) == (404, 200)
        assert live["url"].endswith(f"/trade-api/v2/markets/{APR11_TICKER}")
        assert archive["url"].endswith(f"/trade-api/v2/historical/markets/{APR11_TICKER}")
        assert archive["response"]["market"]["ticker"] == APR11_TICKER

    def test_a_live_404_is_answered_by_the_archive_through_the_same_decoder(self):
        live, archive = _apr11("live_ticker"), _apr11("archive_ticker")
        client = _Client([_Response(404, live["response"]), _Response(200, archive["response"])])
        det = fetch_determination(client, APR11_TICKER, throttle_s=0.0)
        assert client.urls == [live["url"], archive["url"]]
        market = archive["response"]["market"]
        # The venue's own words, verbatim, exactly as a live 200 would be transcribed.
        same = fetch_determination(
            _Client([_Response(200, archive["response"])]), APR11_TICKER, throttle_s=0.0
        )
        assert (det.venue_result, det.venue_status, det.venue_expiration_value) == (
            market["result"], market["status"], market["expiration_value"]
        )  # fmt: skip
        assert (det.venue_result, det.venue_status, det.venue_expiration_value, det.venue_ticker) == (
            same.venue_result, same.venue_status, same.venue_expiration_value, same.venue_ticker
        )  # fmt: skip
        assert (det.http_status, det.fetch_error, det.attachment) == (
            200,
            None,
            ATTACHMENT_CONFIRMED,
        )
        assert det.is_usable
        assert det.source_url == archive["url"] and det.source == "archive"

    def test_absent_from_both_is_still_a_recorded_404(self):
        live = _apr11("live_ticker")
        client = _Client([_Response(404, live["response"]), _Response(404, live["response"])])
        det = fetch_determination(client, APR11_TICKER, throttle_s=0.0)
        assert len(client.urls) == 2 and "/historical/markets/" in client.urls[1]
        assert (det.fetch_error, det.http_status, det.venue_result) == ("HTTP 404", 404, None)
        assert not det.is_usable
        assert det.source == "archive"  # the last word came from the archive

    def test_a_live_answer_never_asks_the_archive(self):
        client = _Client([_Response(200, _market(ticker="T", result="yes", status="finalized"))])
        det = fetch_determination(client, "T", throttle_s=0.0)
        assert len(client.urls) == 1 and "/historical/" not in client.urls[0]
        assert det.source == "live"

    @pytest.mark.parametrize("status", [400, 401, 403, 410, 429, 500, 503])
    def test_only_a_live_404_asks_the_archive(self, status):
        """A transient (retried, then recorded) or any other refusal is not "the market
        left the live endpoint": the archive is not asked. 410 included: `in (404, 410)`
        survived round 1's list. The archive lacks recent markets (its cutoff trails the
        live endpoint), so asking it on a live transient would record a false 404."""
        client = _Client([_Response(status)] * 4)
        det = fetch_determination(client, "T", max_retries=3, throttle_s=0.0)
        assert all("/historical/" not in url for url in client.urls)
        assert det.fetch_error == f"HTTP {status}" and det.source == "live"

    def test_an_archive_transient_is_retried_then_transcribed(self):
        archive = _apr11("archive_ticker")
        client = _Client([_Response(404), _Response(503), _Response(200, archive["response"])])
        det = fetch_determination(client, APR11_TICKER, max_retries=2, throttle_s=0.0)
        assert det.is_usable and det.source == "archive"
        assert client.urls[1] == client.urls[2] == archive["url"]

    def test_an_archive_network_failure_is_a_recorded_failure_at_the_archive(self):
        client = _Client([_Response(404), ConnectionError("reset")])
        det = fetch_determination(client, APR11_TICKER, max_retries=0, throttle_s=0.0)
        assert det.fetch_error == "network error: ConnectionError"
        assert det.source == "archive" and not det.is_usable

    def test_the_archive_is_asked_after_a_pause_not_back_to_back(self, monkeypatch):
        """Paced like the next ticker: get(live), then sleep(throttle_s), then get(archive).
        A --capture-missing run asks 143+ aged-out tickers, so an unpaced second request
        would double the burst."""
        import sibyl.reality.kalshi_determination as kd

        events: list[tuple[str, object]] = []
        archive = _apr11("archive_ticker")

        class _Recording(_Client):
            def get(self, url):
                events.append(("get", "archive" if "/historical/" in url else "live"))
                return super().get(url)

        monkeypatch.setattr(kd.time, "sleep", lambda s: events.append(("sleep", s)))
        client = _Recording([_Response(404), _Response(200, archive["response"])])
        det = fetch_determination(client, APR11_TICKER, throttle_s=0.25)
        assert det.source == "archive"
        assert events == [("get", "live"), ("sleep", 0.25), ("get", "archive")]

    def test_a_live_answer_is_not_paced_by_an_archive_ask(self, monkeypatch):
        import sibyl.reality.kalshi_determination as kd

        slept: list[float] = []
        monkeypatch.setattr(kd.time, "sleep", slept.append)
        fetch_determination(
            _Client([_Response(200, _market(ticker="T", result="no", status="finalized"))]),
            "T",
            throttle_s=0.25,
        )
        assert slept == []


def test_a_prefix_that_is_not_like_literal_refuses_to_import():
    """ARCHIVE_URL_PREFIX is matched with SQL LIKE, so the module refuses (a raise at
    import, which python -O keeps) a prefix holding a LIKE wildcard: here the module's
    own source, run with ``trade_api`` in the archive URL."""
    import sibyl.reality.kalshi_determination as kd

    source = Path(kd.__file__).read_text()
    bad = source.replace("/trade-api/v2/historical/", "/trade_api/v2/historical/")
    assert bad.count("trade_api") == 1, "the archive URL moved"
    with pytest.raises(ValueError, match="LIKE-literal"):
        exec(compile(bad, kd.__file__, "exec"), {"__name__": "kalshi_determination_probe"})  # noqa: S102


# ── rules_primary (#2397, R4 B9): the station and source the market names, verbatim ──
# The 26AUG13 -> 26AUG14 substitution (NWS at "Chicago Midway, IL" -> The Weather Company
# at "Chicago(CLIMDW)") was invisible because no capture kept the market's own text.

SUBSTITUTION = Path(__file__).parent / "fixtures" / "kxhighchi_26aug13_26aug14.json"


def _substitution_leg(role: str, ticker: str) -> dict:
    markets = json.loads(SUBSTITUTION.read_text())["responses"][role]["response"]["markets"]
    (leg,) = [m for m in markets if m["ticker"] == ticker]
    return leg


class TestRulesPrimary:
    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(
                lambda: {"market": _fixture()["markets"]["KXHIGHCHI-26SEP16-B75.5"]["market"]},
                id="live-single-ticker-26SEP16",
            ),
            pytest.param(
                lambda: {
                    "market": _substitution_leg("live_event_twc_era", "KXHIGHCHI-26AUG14-B80.5")
                },
                id="twc-era-no-space-26AUG14",
            ),
            pytest.param(
                lambda: {
                    "market": _substitution_leg("live_event_nws_era", "KXHIGHCHI-26AUG13-B80.5")
                },
                id="nws-era-26AUG13",
            ),
            pytest.param(lambda: _apr11("archive_ticker")["response"], id="archive-26APR11"),
        ],
    )
    def test_the_venues_text_is_copied_byte_for_byte(self, body):
        payload = body()
        market = payload["market"]
        det = fetch_determination(
            _Client([_Response(200, payload)]), market["ticker"], throttle_s=0.0
        )
        # getattr: before the fix the field does not exist, and that must fail as an
        # assertion about the record, not as an AttributeError about the class.
        assert getattr(det, "venue_rules_primary", None) == market["rules_primary"]
        assert det.is_usable

    def test_a_non_string_rules_primary_is_dropped_and_named_never_fatal(self):
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="T", result="no", rules_primary=7))]), "T"
        )
        assert getattr(det, "venue_rules_primary", "unset") is None
        assert det.is_usable and "rules_primary" in (det.scalar_anomaly or "")

    def test_control_an_absent_rules_primary_leaves_the_verdict_usable(self):
        # Passes before and after the fix: the text is evidence ABOUT the settlement, never
        # a condition of reading the verdict.
        det = fetch_determination(
            _Client([_Response(200, _market(ticker="T", result="no", status="finalized"))]), "T"
        )
        assert (det.venue_result, det.venue_status, det.is_usable) == ("no", "finalized", True)
        assert getattr(det, "venue_rules_primary", None) is None
