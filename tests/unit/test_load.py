import asyncio

import httpx

from api_tests.load import Route, Sample, preflight, run_phase, summarize


def test_percentiles_exclude_failed_requests() -> None:
    result = summarize([Sample(200, 1), Sample(200, 2), Sample(503, 90, "HTTP 503")])
    assert result == {
        "requests": 3,
        "statuses": {"200": 2, "503": 1},
        "errors": {"HTTP 503": 1},
        "p50_ms": 1,
        "p95_ms": 2,
        "p99_ms": 2,
        "max_ms": 2,
    }


def test_preflight_adds_detail_route_for_real_catalog_id() -> None:
    event_id = "f77f8564-d5ea-40cb-89d1-1b8431e606f3"

    def endpoint(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/v1/events":
            return httpx.Response(200, json={"items": [{"id": event_id}]})
        if request.url.path == f"/v1/events/{event_id}":
            return httpx.Response(200, json={"id": event_id})
        return httpx.Response(200, json={"items": []})

    async def verify() -> None:
        async with httpx.AsyncClient(
            base_url="http://local.test", transport=httpx.MockTransport(endpoint)
        ) as client:
            routes, probes, stop = await preflight(client, authenticated=False)
        assert stop is None
        assert [route.path for route in routes] == [
            "/v1/events?size=20",
            "/v1/clubs?size=20",
            "/v1/events?query=турнир&size=20",
            "/v1/clubs?query=клуб&size=20",
            f"/v1/events/{event_id}",
        ]
        assert set(probes) == {route.label for route in routes}

    asyncio.run(verify())


def test_rate_limit_stops_phase_after_first_request() -> None:
    async def verify() -> None:
        async with httpx.AsyncClient(
            base_url="http://local.test",
            transport=httpx.MockTransport(lambda _request: httpx.Response(429)),
        ) as client:
            metrics, stop = await run_phase(client, [Route("catalog", "/v1/events")], 5, 2)
        assert stop == "HTTP 429: catalog"
        assert metrics["total"] == summarize([Sample(429, 0, "HTTP 429")])

    asyncio.run(verify())
