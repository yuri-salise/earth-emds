import re

import httpx
import pytest
from app.adapters.eonet import (
    parse_eonet_event,
    get_snapshot_eonet_events,
    fetch_eonet_events,
)
from app.adapters.rest_countries import (
    parse_rest_country_payload,
    fetch_country_profiles,
)
from app.adapters.newsapi import (
    NewsQuotaTracker,
    _parse_rss_pubdate,
    fetch_event_news,
)
from app.config import get_settings
from app.services.spatial import (
    load_admin0_boundaries,
    resolve_event_countries,
)

RSS_BODY = """<rss><channel><item><title>Philippines raises alert at Mayon volcano</title>
<link>https://example.org/mayon</link><pubDate>Mon, 05 Oct 2026 08:30:00 GMT</pubDate>
<source>Example Wire</source></item></channel></rss>"""


@pytest.fixture()
def mock_http(monkeypatch):
    """Route every httpx.AsyncClient request to a handler so provider failures can be simulated."""

    def install(handler):
        real = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
        )

    return install


class TestEonetContractAndSpatial:
    def test_parses_point_linestring_and_polygon_eonet_payloads(self):
        raw_event = {
            "id": "EONET_TEST_01",
            "title": "  Typhoon   Gaemi   Track  ",
            "closed": None,
            "categories": [{"id": "severeStorms", "title": "Severe Storms"}],
            "sources": [{"id": "JTWC", "url": "https://www.metoc.navy.mil/jtwc/"}],
            "geometry": [
                {
                    "magnitudeValue": 65,
                    "magnitudeUnit": "kts",
                    "date": "2026-07-22T06:00:00Z",
                    "type": "Point",
                    "coordinates": [125.4, 15.8],
                },
                {
                    "magnitudeValue": None,
                    "magnitudeUnit": None,
                    "date": "2026-07-23T06:00:00Z",
                    "type": "LineString",
                    "coordinates": [[125.4, 15.8], [123.2, 18.5], [121.5, 21.8]],
                },
            ],
        }
        parsed = parse_eonet_event(raw_event)
        assert parsed["id"] == "EONET_TEST_01"
        assert parsed["title"] == "Typhoon Gaemi Track"
        assert parsed["category"] == "Severe Storms"
        assert parsed["status"] == "open"
        assert parsed["closed_at"] is None
        assert len(parsed["observations"]) == 2
        assert parsed["observations"][0]["magnitude_value"] == 65.0
        assert parsed["observations"][1]["magnitude_value"] is None
        assert parsed["observations"][1]["geom"]["type"] == "LineString"

    def test_bundled_snapshot_holds_only_real_eonet_ids_in_every_category(self):
        events = get_snapshot_eonet_events()
        assert all(re.fullmatch(r"EONET_\d+", ev["id"]) for ev in events)
        assert {ev["category"] for ev in events} == {
            "Wildfires", "Severe Storms", "Volcanoes", "Floods", "Sea and Lake Ice",
        }
        assert "Mayon Volcano, Philippines" in {ev["title"] for ev in events}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["timeout", 500, 429])
    async def test_eonet_failure_reports_error_and_returns_no_events(self, mock_http, failure):
        def handler(request):
            if failure == "timeout":
                raise httpx.ConnectTimeout("simulated")
            return httpx.Response(failure)

        mock_http(handler)
        result = await fetch_eonet_events()
        assert result["outcome"] == "error"
        assert result["events"] == []
        assert result["error_class"] in ("ConnectTimeout", "HTTPStatusError")

    @pytest.mark.asyncio
    async def test_one_failing_category_is_partial_and_keeps_the_rest(self, mock_http):
        def handler(request):
            cat = request.url.params["category"]
            if cat == "floods":
                return httpx.Response(503)
            return httpx.Response(200, json={"events": [{
                "id": f"EONET_{cat}",
                "title": "A &amp; B",
                "categories": [{"id": cat}],
                "geometry": [{"date": "2026-10-01T00:00:00Z", "type": "Point", "coordinates": [0, 0]}],
            }]})

        mock_http(handler)
        result = await fetch_eonet_events()
        assert result["outcome"] == "partial"
        assert result["error_class"] == "HTTPStatusError"
        assert {ev["category"] for ev in result["events"]} == {
            "Wildfires", "Severe Storms", "Volcanoes", "Sea and Lake Ice",
        }
        assert result["events"][0]["title"] == "A & B"

    def test_natural_earth_admin0_dataset_covers_200_plus_territories_and_no_minus_99(self):
        boundaries = load_admin0_boundaries()
        assert len(boundaries) >= 200
        iso_codes = {b["iso_a3"] for b in boundaries}
        assert "-99" not in iso_codes
        for expected in ("PHL", "USA", "JPN", "IDN", "CHL", "AUS", "CAN", "ISL", "ITA"):
            assert expected in iso_codes

    @pytest.mark.parametrize(
        ("lon", "lat", "iso3"),
        [
            (-88.1696, 46.6333, "USA"),  # Craig Lake, Michigan
            (14.5, 46.05, "SVN"),  # Ljubljana
            (31.52, 8.33, "SSD"),  # South Sudan
            (-65.2386, -12.911, "BOL"),  # Bolivia
            (28.2, -29.6, "LSO"),  # Lesotho, an enclave of South Africa
        ],
    )
    def test_real_boundaries_place_inland_points_in_the_right_country(self, lon, lat, iso3):
        matches = resolve_event_countries([{"type": "Point", "coordinates": [lon, lat]}])
        assert [(m["iso_a3"], m["match_method"]) for m in matches] == [(iso3, "intersects")]

    def test_spatial_resolution_intersects_and_coastal_proximity(self):
        # 1. Exact land intersection in Philippines (Mayon Volcano: 123.685, 13.257)
        phl_matches = resolve_event_countries(
            [{"type": "Point", "coordinates": [123.685, 13.257]}]
        )
        assert any(m["iso_a3"] == "PHL" and m["match_method"] == "intersects" for m in phl_matches)

        # 2. Offshore coastal proximity (about 65 km east of Catanduanes)
        coastal_matches = resolve_event_countries(
            [{"type": "Point", "coordinates": [125.0, 13.6]}]
        )
        assert any(
            m["iso_a3"] == "PHL" and m["match_method"] in ("coastal_proximity", "intersects")
            for m in coastal_matches
        )

        # 3. High-latitude coastal proximity (~80 km west of Iceland at 65.5N, > 1.5 deg lon)
        iceland_offshore = resolve_event_countries(
            [{"type": "Point", "coordinates": [-26.2, 65.5]}]
        )
        assert any(
            m["iso_a3"] == "ISL" and m["match_method"] == "coastal_proximity"
            for m in iceland_offshore
        )

        # 4. Deep open ocean (Point Nemo: -123.39, -48.87) -> no country match
        ocean_matches = resolve_event_countries(
            [{"type": "Point", "coordinates": [-123.39, -48.87]}]
        )
        assert ocean_matches == []

    def test_unknown_category_not_misclassified_as_severe_storms(self):
        parsed = parse_eonet_event(
            {
                "id": "EONET_NO_CAT",
                "title": "Unknown Anomaly",
                "categories": [],
                "geometry": [
                    {"date": "2026-10-01T00:00:00Z", "type": "Point", "coordinates": [0.0, 0.0]}
                ],
            }
        )
        assert parsed["category"] == "Uncategorized"

    def test_parses_rss_pubdate_to_utc_iso(self):
        assert _parse_rss_pubdate("Mon, 05 Oct 2026 08:30:00 GMT") == "2026-10-05T08:30:00Z"
        assert _parse_rss_pubdate("invalid-date") is None


class TestRestCountriesContract:
    PHL = {
        "names": {"common": "Philippines"},
        "codes": {"alpha_2": "PH", "alpha_3": "PHL"},
        "population": 117337368,
        "area": {"kilometers": 300000},
        "currencies": {"PHP": {"name": "Philippine peso", "symbol": "₱"}},
    }

    def test_parses_v5_country_payload_and_excludes_unresolved_codes(self):
        parsed = parse_rest_country_payload(self.PHL)
        assert parsed["iso_a3"] == "PHL"
        assert parsed["iso_a2"] == "PH"
        assert parsed["population_density"] == 391
        assert parsed["currencies"] == {"PHP": {"name": "Philippine peso", "symbol": "₱"}}

        as_list = {**self.PHL, "currencies": [{"code": "PHP", "name": "Philippine peso", "symbol": "₱"}]}
        assert parse_rest_country_payload(as_list)["currencies"] == parsed["currencies"]

        assert parse_rest_country_payload({"names": {"common": "X"}, "codes": {"alpha_3": "-99"}}) is None

    @pytest.mark.asyncio
    async def test_without_api_key_reports_partial_and_no_profiles(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "rest_countries_api_key", "")
        result = await fetch_country_profiles()
        assert result == {"outcome": "partial", "profiles": {}, "error_class": "ApiKeyMissing"}

    @pytest.mark.asyncio
    async def test_paginates_with_bearer_key(self, mock_http, monkeypatch):
        monkeypatch.setattr(get_settings(), "rest_countries_api_key", "test-key")
        seen = []

        def handler(request):
            seen.append((request.headers["Authorization"], request.url.params["offset"]))
            return httpx.Response(200, json={"data": {"objects": [self.PHL], "meta": {"more": len(seen) < 3}}})

        mock_http(handler)
        result = await fetch_country_profiles()
        assert result["outcome"] == "success"
        assert set(result["profiles"]) == {"PHL"}
        assert seen == [("Bearer test-key", "0"), ("Bearer test-key", "100"), ("Bearer test-key", "200")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "body", "outcome", "error_class"),
        [
            (429, None, "rate_limited", "HTTP_429"),
            (401, None, "error", "HTTP_401"),
            # The retired v3.1 API answers 200 with a null payload
            (200, {"success": False, "data": None}, "error", "TypeError"),
        ],
    )
    async def test_failures_are_never_reported_as_success(
        self, mock_http, monkeypatch, status, body, outcome, error_class
    ):
        monkeypatch.setattr(get_settings(), "rest_countries_api_key", "test-key")
        mock_http(lambda request: httpx.Response(status, json=body))
        result = await fetch_country_profiles()
        assert (result["outcome"], result["error_class"]) == (outcome, error_class)


class TestNewsApiContractAndBudget:
    ARGS = {
        "event_title": "Mayon Volcano, Philippines",
        "event_category": "Volcanoes",
        "country_names": ["Philippines"],
        "event_dates": ["2026-10-05T00:00:00Z"],
    }

    @pytest.mark.asyncio
    async def test_exhausted_budget_falls_back_to_rss(self, mock_http, monkeypatch):
        monkeypatch.setattr(get_settings(), "newsapi_key", "0123456789abcdef0123")
        quota = NewsQuotaTracker(daily_budget=2, redis_url="")
        quota.consume()
        quota.consume()
        assert quota.can_consume() is False
        assert quota.remaining() == 0
        hosts = []

        def handler(request):
            hosts.append(request.url.host)
            return httpx.Response(200, text=RSS_BODY)

        mock_http(handler)
        result = await fetch_event_news(**self.ARGS, quota_tracker=quota)
        assert hosts == ["news.google.com"]
        assert result["outcome"] == "rate_limited"
        top = result["articles"][0]
        assert (top["score"], top["confidence_label"], top["algorithm_version"]) == (100, "Strong", "v1")
        assert len(top["match_reasons"]) == 4

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["timeout", 500, 429])
    async def test_newsapi_failure_falls_back_to_rss(self, mock_http, monkeypatch, failure):
        monkeypatch.setattr(get_settings(), "newsapi_key", "0123456789abcdef0123")

        def handler(request):
            if request.url.host == "news.google.com":
                return httpx.Response(200, text=RSS_BODY)
            if failure == "timeout":
                raise httpx.ReadTimeout("simulated")
            return httpx.Response(failure)

        mock_http(handler)
        result = await fetch_event_news(
            **self.ARGS, quota_tracker=NewsQuotaTracker(daily_budget=5, redis_url="")
        )
        assert result["outcome"] == ("rate_limited" if failure == 429 else "success")
        assert [a["publisher"] for a in result["articles"]] == ["Example Wire"]

    @pytest.mark.asyncio
    async def test_offline_never_invents_articles(self):
        result = await fetch_event_news(
            **self.ARGS, quota_tracker=NewsQuotaTracker(redis_url=""), force_offline=True
        )
        assert result["articles"] == []
