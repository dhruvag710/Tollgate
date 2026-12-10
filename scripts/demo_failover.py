"""Take the primary mock provider down and bring it back, for the failover demo
(config/providers.demo.yaml: gemini-3.5-flash-lite routes mock first, then Gemini).

    python scripts/demo_failover.py down     # mock_provider fails every request (500)
    python scripts/demo_failover.py up       # mock_provider answers normally again
    python scripts/demo_failover.py status   # each provider's circuit breaker, and the mock

The mocks have no host port in production, so run it inside the compose
network, in the gateway container:

    docker compose -f docker-compose.yml -f docker-compose.prod.yml \\
        exec gateway python scripts/demo_failover.py down

Reads ADMIN_TOKEN (for GET /admin/providers) from the environment, as the
gateway container has it. MOCK_URL and GATEWAY_URL override where it looks.
"""

import argparse
import os
import sys
from typing import Any

import httpx

MOCK_URL = os.environ.get("MOCK_URL", "http://mock_provider:8001")
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8000")
TIMEOUT_S = 5.0

# Every request fails with a 500 before any byte is sent: the gateway fails
# over to the next route. An empty body puts back the mock's startup defaults.
DOWN: dict[str, Any] = {"fail_rate": 1, "fail_mode": "500"}
UP: dict[str, Any] = {}


def set_mock(knobs: dict[str, Any]) -> dict[str, Any]:
    resp = httpx.put(f"{MOCK_URL}/mock/behaviour", json=knobs, timeout=TIMEOUT_S)
    resp.raise_for_status()
    result: dict[str, Any] = resp.json()
    return result


def mock_behaviour() -> dict[str, Any]:
    resp = httpx.get(f"{MOCK_URL}/mock/behaviour", timeout=TIMEOUT_S)
    resp.raise_for_status()
    result: dict[str, Any] = resp.json()
    return result


def breakers() -> list[dict[str, Any]]:
    token = os.environ.get("ADMIN_TOKEN")
    if not token:
        raise SystemExit("error: ADMIN_TOKEN is not set (run this in the gateway container)")
    resp = httpx.get(
        f"{GATEWAY_URL}/admin/providers",
        headers={"Authorization": f"Bearer {token}"},
        timeout=TIMEOUT_S,
    )
    resp.raise_for_status()
    providers: list[dict[str, Any]] = resp.json()["providers"]
    return providers


def describe_mock(behaviour: dict[str, Any]) -> str:
    if behaviour["fail_rate"] >= 1:
        return f"DOWN (every request fails: {behaviour['fail_mode']})"
    if behaviour["fail_rate"] > 0:
        return f"flaky ({behaviour['fail_rate']:.0%} of requests fail: {behaviour['fail_mode']})"
    return "UP"


def print_status() -> None:
    print(f"mock_provider: {describe_mock(mock_behaviour())}")
    print()
    print(f"{'provider':<16} {'breaker':<10} {'requests':>8} {'failures':>8}  retry_in_s")
    for p in breakers():
        retry = "" if p["retry_in_s"] is None else f"{p['retry_in_s']:.1f}"
        print(f"{p['name']:<16} {p['state']:<10} {p['requests']:>8} {p['failures']:>8}  {retry}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Control the failover demo's primary mock.")
    parser.add_argument("action", choices=["down", "up", "status"])
    args = parser.parse_args(argv)
    try:
        if args.action == "down":
            print(f"mock_provider: {describe_mock(set_mock(DOWN))}")
            print("Requests for gemini-3.5-flash-lite now fail over to Gemini.")
        elif args.action == "up":
            print(f"mock_provider: {describe_mock(set_mock(UP))}")
            print("An open breaker closes after its cooldown, once a probe request succeeds.")
        else:
            print_status()
    except httpx.HTTPError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
