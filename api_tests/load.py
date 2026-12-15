"""Ограниченный прогон читающих API через шлюз тестового стенда."""

import argparse
import asyncio
import json
import math
import os
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx

from api_tests.settings import Settings

PROFILES = {"smoke": ((1, 5),), "2rps": ((2, 30),), "2-to-5rps": ((2, 30), (5, 60))}
MAX_IN_FLIGHT = 4
REQUEST_TIMEOUT = 3.0
AUTH_PATHS = (
    "/v1/me/friends",
    "/v1/me/tickets",
    "/v1/me/complaints",
    "/v1/me/notification-settings",
)


@dataclass(frozen=True)
class Route:
    label: str
    path: str


@dataclass(frozen=True)
class Sample:
    status: int | None
    elapsed_ms: float
    error: str | None = None

    @property
    def backend_failure(self) -> bool:
        return self.status is None or self.status >= 500


async def get(client: httpx.AsyncClient, path: str) -> tuple[Sample, httpx.Response | None]:
    clock = asyncio.get_running_loop().time
    start = clock()
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            response = await client.get(path)
    except (TimeoutError, httpx.TimeoutException):
        return Sample(None, (clock() - start) * 1000, "timeout"), None
    except httpx.RequestError as error:
        return Sample(None, (clock() - start) * 1000, type(error).__name__), None

    elapsed = (clock() - start) * 1000
    if response.status_code != 200:
        return Sample(response.status_code, elapsed, f"HTTP {response.status_code}"), response
    try:
        data = response.json()
    except ValueError:
        return Sample(200, elapsed, "invalid JSON"), response
    if not isinstance(data, dict):
        return Sample(200, elapsed, "expected JSON object"), response
    return Sample(200, elapsed), response


def first_id(response: httpx.Response | None) -> UUID | None:
    if response is None:
        return None
    try:
        items = response.json()["items"]
        return UUID(items[0]["id"]) if items else None
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None


async def preflight(
    client: httpx.AsyncClient, authenticated: bool
) -> tuple[list[Route], dict[str, Sample], str | None]:
    routes = [Route(f"{path} (catalog)", f"{path}?size=20") for path in ("/v1/events", "/v1/clubs")]
    routes.extend(
        [
            Route("/v1/events (search)", "/v1/events?query=турнир&size=20"),
            Route("/v1/clubs (search)", "/v1/clubs?query=клуб&size=20"),
        ]
    )
    if authenticated:
        routes.extend(Route(path, path) for path in AUTH_PATHS)
    ready: list[Route] = []
    probes: dict[str, Sample] = {}
    for route in routes:
        sample, response = await get(client, route.path)
        probes[route.label] = sample
        if sample.status == 429 or sample.backend_failure:
            return ready, probes, f"preflight: {route.label} {sample.error}"
        if sample.error is not None:
            continue
        ready.append(route)
        if route.label.endswith(" (catalog)") and (item := first_id(response)) is not None:
            resource = route.path.split("?", 1)[0]
            routes.append(Route(f"{resource}/{{id}}", f"{resource}/{item}"))
    return ready, probes, None


def percentile(sorted_samples: list[float], fraction: float) -> float | None:
    if not sorted_samples:
        return None
    return round(sorted_samples[math.ceil(len(sorted_samples) * fraction) - 1], 1)


def summarize(samples: list[Sample]) -> dict[str, object]:
    latencies = sorted(sample.elapsed_ms for sample in samples if sample.error is None)
    statuses = Counter(str(sample.status) for sample in samples if sample.status is not None)
    errors = Counter(sample.error for sample in samples if sample.error is not None)
    return {
        "requests": len(samples),
        "statuses": dict(statuses),
        "errors": dict(errors),
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
        "p99_ms": percentile(latencies, 0.99),
        "max_ms": round(latencies[-1], 1) if latencies else None,
    }


async def run_phase(
    client: httpx.AsyncClient, routes: list[Route], rate: int, duration: int
) -> tuple[dict[str, object], str | None]:
    clock = asyncio.get_running_loop().time
    samples: dict[str, list[Sample]] = {route.label: [] for route in routes}
    started = skipped = failures = 0
    stop: str | None = None
    pending: set[asyncio.Task[None]] = set()

    async def request(route: Route) -> None:
        nonlocal failures, stop
        sample, _ = await get(client, route.path)
        samples[route.label].append(sample)
        if sample.status == 429:
            stop = stop or f"HTTP 429: {route.label}"
        if sample.backend_failure:
            failures += 1
            if failures >= 3:
                stop = stop or "three consecutive transport errors, timeouts or HTTP 5xx"
        else:
            failures = 0

    start = clock()
    async with asyncio.TaskGroup() as group:
        for index in range(rate * duration):
            if stop is not None:
                break
            if len(pending) >= MAX_IN_FLIGHT:
                skipped += 1
            else:
                task = group.create_task(request(routes[index % len(routes)]))
                pending.add(task)
                task.add_done_callback(pending.discard)
                started += 1
            await asyncio.sleep(1 / rate)
        offered_for = clock() - start

    return {
        "target_rps": rate,
        "target_duration_s": duration,
        "offered_for_s": round(offered_for, 3),
        "wall_duration_s": round(clock() - start, 3),
        "actual_rps": round(started / offered_for, 2),
        "skipped_slots": skipped,
        "total": summarize(
            [sample for route_samples in samples.values() for sample in route_samples]
        ),
        "routes": {label: summarize(items) for label, items in samples.items()},
    }, stop


async def run(base_url: str, profile: str, token: str | None) -> dict[str, object]:
    report: dict[str, object] = {
        "started_at": datetime.now(UTC).isoformat(),
        "base_url": base_url,
        "profile": profile,
        "authenticated": token is not None,
        "max_in_flight": MAX_IN_FLIGHT,
        "timeout_seconds": REQUEST_TIMEOUT,
    }
    headers = {"User-Agent": "tusumba-api-tests/load-19736"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    phases = []
    async with httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        trust_env=False,
        limits=httpx.Limits(max_connections=MAX_IN_FLIGHT),
    ) as client:
        routes, probes, stop = await preflight(client, token is not None)
        report["preflight"] = {label: asdict(sample) for label, sample in probes.items()}
        report["routes"] = {route.label: route.path for route in routes}
        if not routes:
            stop = stop or "no routes passed preflight"
        for rate, duration in PROFILES[profile]:
            if stop is not None:
                break
            result, stop = await run_phase(client, routes, rate, duration)
            phases.append(result)
    report.update(phases=phases, stopped=stop, finished_at=datetime.now(UTC).isoformat())
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, required=True)
    parser.add_argument("--output", type=Path, help="Записать метрики JSON в файл")
    args = parser.parse_args()
    settings = Settings()
    url = settings.gateway_url
    if url.username or url.password or url.query or url.fragment:
        parser.error("API_TEST_GATEWAY_URL должен содержать только адрес шлюза")
    report = asyncio.run(
        run(str(url), args.profile, os.environ.get("API_TEST_ACCESS_TOKEN") or None)
    )
    output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output is None:
        print(output, end="")
    else:
        args.output.write_text(output, encoding="utf-8")
    return int(report["stopped"] is not None)


if __name__ == "__main__":
    raise SystemExit(main())
