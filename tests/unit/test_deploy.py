"""The single-server deployment: docker-compose.prod.yml over docker-compose.yml,
deploy/Caddyfile and config/providers.demo.yaml."""

import os
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from tests.helpers import ROOT
from tollgate.config import load_providers_file

PROD = ROOT / "docker-compose.prod.yml"
DEMO_PROVIDERS = ROOT / "config" / "providers.demo.yaml"


class Reset:
    """compose's `!reset` tag: drop the value the base file gave."""


class ComposeLoader(yaml.SafeLoader):
    pass


ComposeLoader.add_constructor("!reset", lambda loader, node: Reset())


def load(path: Any) -> dict[str, Any]:
    data: dict[str, Any] = yaml.load(path.read_text(encoding="utf-8"), Loader=ComposeLoader)
    return data


def published_ports() -> dict[str, list[Any]]:
    """Each service's ports with the prod file applied: compose appends an
    override's ports to the base file's, unless the override resets them."""
    base = load(ROOT / "docker-compose.yml")["services"]
    prod = load(PROD)["services"]
    ports: dict[str, list[Any]] = {}
    for name in base.keys() | prod.keys():
        override = prod.get(name, {}).get("ports", [])
        kept = [] if isinstance(override, Reset) else base.get(name, {}).get("ports", [])
        ports[name] = [*kept, *([] if isinstance(override, Reset) else override)]
    return ports


def test_only_caddy_publishes_host_ports() -> None:
    ports = published_ports()
    assert {"gateway", "postgres", "redis", "mock_provider", "mock_provider_secondary"} <= set(
        ports
    )
    assert {name for name, published in ports.items() if published} == {"caddy"}
    assert sorted(ports["caddy"]) == ["443:443", "80:80"]


def test_the_gateway_runs_in_production_mode_behind_caddy() -> None:
    env = load(PROD)["services"]["gateway"]["environment"]
    assert env["DEV_MODE"] == "false"
    assert env["TRUST_PROXY_HEADERS"] == "true"
    assert env["PROVIDERS_CONFIG"] == "config/providers.demo.yaml"
    # Secrets come only from .env: compose refuses to start without them, and
    # no development default can stand in.
    for name in ("KEY_PEPPER", "ADMIN_TOKEN", "SESSION_SECRET", "GEMINI_API_KEY"):
        assert env[name].startswith(f"${{{name}:?"), name
    assert "${POSTGRES_PASSWORD:?" in env["DATABASE_URL"]


def test_every_long_running_service_restarts_and_has_a_memory_limit() -> None:
    services = load(PROD)["services"]
    for name, service in services.items():
        assert service["deploy"]["resources"]["limits"]["memory"], name
        assert service["restart"] == ("no" if name == "migrate" else "unless-stopped"), name


def test_caddy_streams_unbuffered_and_hides_metrics() -> None:
    caddyfile = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "reverse_proxy gateway:8000" in caddyfile
    assert "flush_interval -1" in caddyfile
    assert "@metrics path /metrics" in caddyfile and "respond @metrics 404" in caddyfile
    # Clients can't choose X-Forwarded-For: Caddy trusts no proxy's header.
    directives = [line.split("#")[0] for line in caddyfile.splitlines()]
    assert not any("trusted_proxies" in line for line in directives)
    assert any("header_up X-Forwarded-For {remote_host}" in line for line in directives)


def test_the_demo_providers_file_loads_and_routes_to_defined_providers() -> None:
    config = load_providers_file(DEMO_PROVIDERS)
    defined = {p.name for p in config.providers}
    assert defined == {"gemini", "mock", "mock-secondary"}
    for model, cfg in config.models.items():
        assert set(cfg.routes) <= defined, model
    assert config.models["gemini-3.1-flash-lite"].routes == ["gemini"]
    assert config.models["gemini-3.5-flash-lite"].routes == ["mock", "gemini"]
    assert config.models["mock-fast"].routes == ["mock", "mock-secondary"]
    (gemini,) = (p for p in config.providers if p.name == "gemini")
    assert gemini.api_key_env == "GEMINI_API_KEY"
    assert not gemini.forward_mock_headers


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker CLI")
def test_compose_accepts_the_merged_files() -> None:
    env = {
        **os.environ,
        **{
            name: "x" * 32
            for name in (
                "DOMAIN",
                "POSTGRES_PASSWORD",
                "KEY_PEPPER",
                "ADMIN_TOKEN",
                "SESSION_SECRET",
                "GEMINI_API_KEY",
            )
        },
    }
    args = ["docker", "compose", "-f", "docker-compose.yml", "-f", str(PROD.name), "config", "-q"]
    result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    # And it refuses to run with a secret missing.
    del env["SESSION_SECRET"]
    result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "SESSION_SECRET" in result.stderr
