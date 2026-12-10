"""Process settings (env) and the provider/model routing file (YAML)."""

from decimal import Decimal
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Matches the docker compose stack's published ports.
DEFAULT_DATABASE_URL = "postgresql+asyncpg://tollgate:tollgate@localhost:5432/tollgate"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
# The docker compose stack's out-of-the-box secrets, accepted only with dev_mode.
DEV_KEY_PEPPER = "dev-only-pepper-change-me"
DEV_ADMIN_TOKEN = "dev-only-admin-token"
DEV_SESSION_SECRET = "dev-only-session-secret"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    providers_config: Path = Path("config/providers.yaml")
    max_request_body_bytes: int = 1_048_576
    upstream_max_connections: int = 1000
    upstream_max_keepalive: int = 200
    # How often each provider's hostname is looked up, in the background: no
    # request ever waits on a lookup (providers/resolver.py).
    provider_dns_refresh_s: float = Field(default=5.0, gt=0)
    log_level: str = "INFO"
    # uvicorn's worker count (it reads WEB_CONCURRENCY itself); metrics assume one.
    web_concurrency: int = 1
    # Report per-stage timings in a Server-Timing response header (diagnostics).
    server_timing: bool = False

    database_url: str = DEFAULT_DATABASE_URL
    # Bounds every query, so an auth lookup can't outlive a cache invalidation.
    db_command_timeout_s: float = 5.0
    redis_url: str = DEFAULT_REDIS_URL
    # Connecting to Redis and each command: a dead Redis is a quick 503.
    redis_timeout_s: float = 1.0
    # A bounded pool: under a burst, commands wait for a connection instead of
    # each opening its own.
    redis_max_connections: int = 100
    # Opened at startup (capped at the pool size), so a cold gateway doesn't
    # open them in the middle of its first burst.
    redis_min_connections: int = 100
    # How long a command may wait for a free connection. A burst queues through
    # the pool in milliseconds; this only sheds load when Redis is slow.
    redis_pool_timeout_s: float = 5.0
    # TPM tokens reserved for the completion of a request that sets no max_tokens.
    tpm_default_max_tokens: int = 1024
    # The response cache (SPEC Phase 2.3): only requests at or below this
    # temperature are cached; exact-match entries live this long, and larger
    # ones aren't stored.
    cache_max_temperature: float = Field(default=0.3, ge=0)
    exact_cache_ttl_s: int = Field(default=86_400, ge=1)
    exact_cache_max_entry_bytes: int = Field(default=262_144, ge=1)
    # The semantic layer (Phase 2.4), off by default: on only once all four of
    # the model, the verifier and their thresholds are set, from B4's
    # evaluation (BENCHMARKS.md: all-MiniLM-L6-v2 at 0.68, then
    # cross-encoder/nli-deberta-v3-xsmall at 0.90). The embedding model finds
    # the nearest entry, a candidate if its similarity is at least the
    # threshold; the verifier, a cross-encoder, checks the candidate, which
    # answers only if the check scores at least the verifier's threshold.
    # Revisions pin each model's commit on the Hugging Face Hub.
    semantic_cache_model: str | None = None
    semantic_cache_model_revision: str | None = None
    semantic_cache_threshold: float | None = Field(default=None, gt=0, le=1)
    semantic_cache_verifier: str | None = None
    semantic_cache_verifier_revision: str | None = None
    semantic_cache_verifier_threshold: float | None = Field(default=None, gt=0, le=1)
    semantic_cache_ttl_s: int = Field(default=86_400, ge=1)
    # PyTorch threads for each model: one, as a replica runs on one CPU.
    semantic_cache_threads: int = Field(default=1, ge=1)
    # Each model has one thread of its own and room for this many calls waiting
    # for it; a request that finds no room skips the layer (a miss).
    semantic_cache_queue_size: int = Field(default=4, ge=0)
    # How long each model's call may take, the wait for its thread included,
    # before the request gives up on the layer (a miss that stores nothing).
    # About five times B4's p99 for the embedding (18.5 ms) and three times the
    # check's (309 ms): they cut off a stall, not the usual call.
    semantic_cache_embed_timeout_ms: float = Field(default=100.0, gt=0)
    semantic_cache_verify_timeout_ms: float = Field(default=1000.0, gt=0)
    # How often expired entries are deleted.
    semantic_cache_sweep_s: float = Field(default=300.0, gt=0)
    # The usage ledger's writer: a batch insert every interval or batch size,
    # whichever comes first, and how long shutdown waits for the last ones.
    ledger_batch_size: int = Field(default=200, ge=1)
    ledger_flush_interval_s: float = Field(default=0.5, gt=0)
    ledger_shutdown_timeout_s: float = 10.0
    # HMAC key for stored API key hashes. Changing it invalidates every key.
    key_pepper: SecretStr = Field(min_length=16)
    # The admin API is disabled unless this is set.
    admin_token: SecretStr | None = Field(default=None, min_length=16)
    # Signs users' session cookies. Login is disabled unless this is set;
    # changing it logs everyone out.
    session_secret: SecretStr | None = Field(default=None, min_length=16)
    # Behind a proxy, the login rate limit counts by the left-most address of
    # X-Forwarded-For instead of the connection's. Only safe if the proxy sets
    # that header itself rather than appending to the client's.
    trust_proxy_headers: bool = False
    # Accept the development secrets above; for local development only.
    dev_mode: bool = False

    @model_validator(mode="after")
    def _no_development_secrets(self) -> Self:
        if self.dev_mode:
            return self
        if self.key_pepper.get_secret_value() == DEV_KEY_PEPPER:
            raise ValueError(
                "KEY_PEPPER is the development default: set a secret one "
                "(or DEV_MODE=true for local development only)"
            )
        if self.admin_token is not None and self.admin_token.get_secret_value() == DEV_ADMIN_TOKEN:
            raise ValueError(
                "ADMIN_TOKEN is the development default: set a secret one, or unset it "
                "(or DEV_MODE=true for local development only)"
            )
        if (
            self.session_secret is not None
            and self.session_secret.get_secret_value() == DEV_SESSION_SECRET
        ):
            raise ValueError(
                "SESSION_SECRET is the development default: set a secret one, or unset it "
                "(or DEV_MODE=true for local development only)"
            )
        return self

    @property
    def uses_development_secrets(self) -> bool:
        return (
            self.key_pepper.get_secret_value() == DEV_KEY_PEPPER
            or (
                self.admin_token is not None
                and self.admin_token.get_secret_value() == DEV_ADMIN_TOKEN
            )
            or (
                self.session_secret is not None
                and self.session_secret.get_secret_value() == DEV_SESSION_SECRET
            )
        )


class BreakerConfig(BaseModel):
    """A provider's circuit breaker (SPEC Phase 2.1): OPEN once at least
    `failure_ratio` of at least `min_requests` attempts in a `window_s` window
    have failed; one probe request after `cooldown_s` decides whether it closes."""

    model_config = ConfigDict(extra="forbid")

    window_s: float = Field(default=10.0, gt=0)
    min_requests: int = Field(default=20, ge=1)
    failure_ratio: float = Field(default=0.5, gt=0, le=1)
    cooldown_s: float = Field(default=30.0, gt=0)


class BreakerOverrides(BaseModel):
    """A provider's departures from the file's breaker defaults."""

    model_config = ConfigDict(extra="forbid")

    window_s: float | None = Field(default=None, gt=0)
    min_requests: int | None = Field(default=None, ge=1)
    failure_ratio: float | None = Field(default=None, gt=0, le=1)
    cooldown_s: float | None = Field(default=None, gt=0)


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type: Literal["openai_compat"]
    base_url: str
    api_key_env: str | None = None
    # Each read from the provider; also the wait for the first byte, unless
    # first_byte_timeout_s is shorter.
    timeout_s: float = Field(default=60.0, gt=0)
    # About a second: a provider that can't be connected to costs a request
    # this much before it fails over. A little over 1 s, since TCP resends a
    # lost SYN at 1 s, so one lost packet doesn't count as a dead provider.
    connect_timeout_s: float = Field(default=1.1, gt=0)
    # How long, from sending the request, to wait for the first byte of the
    # response: for a stream, its first chunk; otherwise the response itself.
    # A request that times out before it fails over to the next provider.
    first_byte_timeout_s: float | None = Field(default=None, gt=0)
    breaker: BreakerOverrides = BreakerOverrides()
    # Forward X-Mock-* request headers upstream. Only for mock_provider.
    forward_mock_headers: bool = False


class Price(BaseModel):
    input: Decimal
    output: Decimal


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routes: list[str] = Field(min_length=1)
    price_per_1m: Price


class ProvidersFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providers: list[ProviderConfig]
    models: dict[str, ModelConfig]
    # Every provider's breaker, unless the provider overrides a setting.
    breaker: BreakerConfig = BreakerConfig()

    @model_validator(mode="after")
    def _check_references(self) -> Self:
        names = [p.name for p in self.providers]
        if len(names) != len(set(names)):
            raise ValueError("provider names must be unique")
        for model, cfg in self.models.items():
            unknown = [r for r in cfg.routes if r not in names]
            if unknown:
                raise ValueError(f"model {model!r} routes to unknown provider(s): {unknown}")
            if len(cfg.routes) != len(set(cfg.routes)):
                raise ValueError(f"model {model!r} lists a provider twice in its routes")
        return self

    def breaker_for(self, provider: ProviderConfig) -> BreakerConfig:
        """The provider's breaker: the file's defaults with its overrides."""
        overrides = provider.breaker.model_dump(exclude_none=True)
        return self.breaker.model_copy(update=overrides)


def load_providers_file(path: Path) -> ProvidersFile:
    with path.open(encoding="utf-8") as f:
        return ProvidersFile.model_validate(yaml.safe_load(f))
