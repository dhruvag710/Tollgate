# Tollgate — Project Specification

> A self-hosted, OpenAI-compatible LLM gateway with multi-tenant auth, atomic rate limiting, usage metering, provider failover, and a semantic cache.

Apps point their OpenAI SDK at Tollgate instead of a provider by changing only the `base_url`. Tollgate authenticates the tenant, enforces limits and budgets, serves from cache when safe, routes to a healthy provider, streams the response back, and records exactly what it cost.

---

## 0. Ground rules

1. **Every number on the resume comes from `BENCHMARKS.md`.** Every number in `BENCHMARKS.md` comes from a script in `bench/`, with the hardware and workload stated next to it. Targets in this spec are *goals*, not results.
2. **Tests and load tests never hit real providers.** They use `mock_provider/`. Real keys are only for manual smoke tests.
3. **Build in milestone order.** A milestone is done only when all its acceptance criteria pass in CI.

---

## 1. Goals and non-goals

**Goals**
- Drop-in OpenAI compatibility for `/v1/chat/completions` (streaming and non-streaming)
- Correct rate limiting under concurrency, across multiple gateway replicas
- Accurate per-tenant usage and cost accounting, with no lost events
- Graceful handling of provider failures (timeouts, 5xx, 429s)
- A semantic cache whose false-hit rate is measured, not assumed
- Low, measured overhead added by the gateway

**Non-goals**
- Not a production SaaS. No signup flow, payments, or multi-region.
- No embeddings, images, or audio endpoints in v1/v2. Chat completions only.
- No custom model hosting. Local models are reached via Ollama's OpenAI-compatible API.

---

## 2. Tech stack

| Layer | Choice | Why |
|---|---|---|
| API | Python 3.12, FastAPI, Uvicorn | Async I/O for streaming, familiar |
| HTTP client | `httpx.AsyncClient` (pooled) | Streaming support, connection reuse |
| DB | PostgreSQL 16 + pgvector | Tenants, keys, usage ledger, cache vectors |
| ORM / migrations | SQLAlchemy 2.0 (async) + Alembic | |
| Cache / limits | Redis 7 | Lua scripts for atomic limiting, key cache, breaker state, streams |
| Token counting | `tiktoken` | Prompt token estimation for TPM reservations |
| Embeddings (v2) | `sentence-transformers`, small model chosen by benchmark | |
| Testing | pytest, pytest-asyncio, httpx, testcontainers | Real Postgres/Redis in tests |
| Load testing | k6 | Scriptable, accurate latency percentiles |
| Observability | prometheus-client, structlog (JSON logs) | |
| Infra | Docker Compose, nginx (multi-replica tests), GitHub Actions | |

---

## 3. Repository structure

```
tollgate/
├── CLAUDE.md                      # instructions for Claude Code
├── SPEC.md                        # this file
├── README.md                      # pitch, architecture diagram, quickstart, headline numbers
├── BENCHMARKS.md                  # measured results only, with hardware + workload
├── pyproject.toml
├── Dockerfile
├── docker-compose.yml             # gateway, postgres, redis, mock_provider
├── docker-compose.scale.yml       # 3 gateway replicas behind nginx
├── docker-compose.semantic.yml    # v2: the semantic cache on, models baked into the image
├── nginx/nginx.conf
├── .env.example
├── config/
│   ├── providers.yaml             # base URLs, models, prices, timeouts
│   └── providers.test.yaml        # everything points at mock_provider
├── migrations/                    # alembic
│   └── versions/
├── src/tollgate/
│   ├── main.py                    # app factory, lifespan (pools, clients)
│   ├── config.py                  # pydantic-settings
│   ├── deps.py                    # FastAPI dependencies
│   ├── errors.py                  # OpenAI-style error responses
│   ├── api/
│   │   ├── v1/chat.py             # POST /v1/chat/completions
│   │   ├── v1/models.py           # GET /v1/models
│   │   ├── admin/tenants.py
│   │   ├── admin/keys.py
│   │   ├── admin/usage.py
│   │   └── health.py              # /healthz, /readyz, /metrics
│   ├── auth/
│   │   ├── keys.py                # generation, hashing, verification
│   │   └── dependency.py          # resolves API key -> TenantContext
│   ├── ratelimit/
│   │   ├── lua/
│   │   │   ├── token_bucket.lua
│   │   │   ├── sliding_window.lua     # v2, not built (Phase 2.5 not started)
│   │   │   ├── tpm_reserve.lua
│   │   │   └── tpm_reconcile.lua
│   │   ├── limiter.py             # loads scripts (EVALSHA), exposes check()
│   │   └── estimate.py            # prompt token estimation
│   ├── providers/
│   │   ├── base.py                # Provider protocol
│   │   ├── openai_compat.py       # OpenAI, OpenRouter, Ollama, mock
│   │   ├── gemini.py              # v2 (via OpenAI-compatible endpoint or adapter)
│   │   ├── registry.py            # builds providers from YAML
│   │   └── resolver.py            # v2: hostnames looked up in the background
│   ├── routing/
│   │   ├── router.py              # v1: static; v2: priority + failover
│   │   └── circuit_breaker.py     # v2, state in Redis
│   ├── cache/                     # v2
│   │   ├── exact.py               # hash-based exact-match layer
│   │   ├── semantic.py            # pgvector similarity layer, two stages
│   │   ├── embedder.py            # stage 1: the embedding model
│   │   ├── verifier.py            # stage 2: the NLI cross-encoder's check
│   │   ├── pool.py                # a bounded thread pool per model
│   │   ├── policy.py              # what is cacheable
│   │   └── replay.py              # cached text -> SSE chunks
│   ├── usage/
│   │   ├── pricing.py
│   │   ├── ledger.py              # v1: batched background writer
│   │   ├── stream_consumer.py     # v2: Redis Streams consumer, not built (Phase 2.2 not started)
│   │   └── budget.py
│   ├── streaming/sse.py           # passthrough, usage capture, disconnect handling
│   ├── db/
│   │   ├── models.py
│   │   └── session.py
│   └── observability/
│       ├── metrics.py
│       └── logging.py
├── mock_provider/
│   ├── app.py                     # fake OpenAI-compatible server
│   └── Dockerfile
├── tests/
│   ├── conftest.py
│   ├── unit/
│   ├── integration/
│   ├── concurrency/
│   └── chaos/
├── bench/
│   ├── k6/
│   │   ├── overhead.js
│   │   ├── ratelimit_storm.js
│   │   ├── cache_workload.js      # v2
│   │   └── failover.js            # v2
│   ├── cache_eval/                # v2
│   │   ├── build_pairs.py
│   │   ├── adversarial_pairs.jsonl
│   │   ├── eval_threshold.py
│   │   ├── compare_embedders.py
│   │   └── two_stage.py           # embedding model, then a cross-encoder
│   ├── workloads/make_workload.py # B5's stream; b5_workload.json: its ids
│   ├── run_all.sh                 # v1: B1, B1b, B2
│   ├── run_v2.sh                  # v2: B5, B3 (v2_report.py: their tables)
│   └── results/                   # raw JSON outputs, committed
├── scripts/
│   ├── create_tenant.py
│   ├── fetch_models.py            # the semantic image's models, at pinned revisions
│   └── seed_dev.py
└── .github/workflows/ci.yml
```

---

## 4. Request lifecycle

```
client
  │  POST /v1/chat/completions   (Authorization: Bearer tg_live_...)
  ▼
[1] request_id assigned, timer started
[2] Auth: hash key -> Redis key-cache (TTL 60s) -> fallback Postgres -> TenantContext
[3] Budget check: month-to-date spend < monthly budget          (v1)
[4] Rate limit (one Lua call): RPM token bucket + TPM reservation
        └─ reject -> 429 + Retry-After + X-RateLimit-* headers
[5] Cache lookup (v2): exact layer (read in [4]'s Lua call), then semantic layer
        └─ HIT -> return cached response (replayed as SSE if stream=true)
[6] Route: pick provider by model + priority, skip OPEN breakers (v2)
[7] Call provider; stream chunks straight through
        └─ failure BEFORE first byte -> retry on next provider (v2)
        └─ failure AFTER first byte  -> terminate stream with error event (no retry)
[8] On completion: actual usage -> reconcile TPM reservation
[9] Emit usage event (async) -> ledger
[10] Store in cache if cacheable (v2)
```

**Auth, budget and rate limit share one Redis call.** When the key is cached, steps [2], [3] and [4] run as a single Lua script: it authenticates from the key cache and, if the entry is current, checks the budget and then both rate limits, with the tenant's budget and limits as stored in it. A request over budget takes nothing from the rate limits. A cached request therefore costs one Redis round trip before routing; a cache miss adds the Postgres lookup and a separate admission call. From v2 the admission call also reads the circuit breakers of the requested model's providers, so step [6] adds no round trip. The TPM reservation (`estimated_prompt_tokens + max_completion_tokens`, else `max_tokens`, else `TPM_DEFAULT_MAX_TOKENS`) has to be known for that call, so the body is read and estimated before it. A missing or malformed key is still rejected first, before the body is read. A request turned away with a 429 records a `rate_limited` usage event with zero tokens.

**Budgets admit while spend is below the budget; overshoot is bounded.** A request's cost is only known once it finishes, so a request is admitted while month-to-date spend is below the budget and refused with a 402 (`insufficient_quota` / `budget_exceeded`, recorded as a zero-token `budget_exceeded` usage event) once it isn't. Requests already in flight when spend crosses the budget still finish, so spend can overshoot by at most their cost: with K requests in flight, under K × the largest request's cost. Nothing is reserved up front: a reservation could not cover a completion with no `max_tokens`, and one left unsettled would stay in the counter for the rest of the month. Spend is kept in Redis in integer micro-dollars, so it sums exactly what the ledger's `cost_usd` does, under the month (UTC) given by Redis server time. A missing counter (the month's first request, or Redis lost its data) is refilled from the ledger's month-to-date `SUM(cost_usd)` with `SET NX`, and costs are only added to a counter that exists, so a refill never overwrites them. Events still queued for the ledger aren't in that sum: a refill can miss up to `LEDGER_FLUSH_INTERVAL_S` of a tenant's spend. Without Postgres to refill from, the request fails closed (503).

**Reconciliation runs off the response path.** Step [8] runs just after the usage event is recorded, as a background task that shutdown waits for, and in one Redis call settles the request: it adds the request's cost to the month's spend, and reconciles its TPM reservation, refunding or charging `actual - reserved` (the balance may go negative and refill pays it back) and never taking the bucket past its limit. If Redis is unavailable then, the bucket keeps the full reservation until refill, which only errs towards admitting less. A request rejected after reserving (say, a model the tenant may not use) gives its reservation back.

**Usage invariant:** every request that reaches a provider (step [7]) produces exactly one usage event, whatever happens: `success`, `provider_error`, `client_disconnect`, `gateway_shutdown` (cut off by a gateway shutdown) or `gateway_error` (an internal error in the gateway). Streaming and non-streaming alike. The event records whatever usage is known: what the provider reported, otherwise, once the request has been sent, a tiktoken estimate (`usage_estimated = TRUE`) of the prompt plus any completion text received, since the provider may bill a request it received even if no response comes back. It records zero tokens only if the request was never sent, or if the provider answered with an error status (nothing is billed for those). Shutdown waits for cut-off requests to record their events before closing anything.

**With failover (v2) the one event covers every attempt.** `attempts` counts the providers tried and `provider` is the last of them. Its tokens are the last attempt's, as above, plus a prompt estimate for each earlier attempt that was sent but never answered, which its provider may still bill; `usage_estimated` is set if any part is an estimate. Earlier attempts answered with an error status, or never sent, add nothing.

**Reconciliation limit:** a stream the gateway abandons while the provider is still sending can't reconcile exactly with the provider's count. Tokens the provider has already sent are still in flight when the gateway hangs up, so the provider counts them and the gateway never sees them. This always applies to `client_disconnect`, and to `gateway_shutdown` or `gateway_error` when they strike mid-stream. Prompt tokens still match exactly; only completion tokens can fall short, by a bounded amount (see C4). Every other event reconciles exactly.

**Response headers added:** `X-Request-ID`, `X-Tollgate-Provider`, `X-Tollgate-Cache: HIT|MISS|BYPASS`, `X-RateLimit-Limit-Requests`, `X-RateLimit-Remaining-Requests`, `X-RateLimit-Remaining-Tokens`, `Retry-After` (on 429).

**Error format:** always the OpenAI shape, so SDKs parse it:
```json
{"error": {"message": "...", "type": "rate_limit_exceeded", "code": "rpm_exceeded"}}
```

---

## 5. Data model

### 5.1 PostgreSQL

```sql
CREATE TABLE tenants (
  id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name                  TEXT NOT NULL UNIQUE,
  rpm_limit             INT  NOT NULL DEFAULT 60,
  tpm_limit             INT  NOT NULL DEFAULT 100000,
  monthly_budget_usd    NUMERIC(12,4),            -- NULL = unlimited
  allowed_models        TEXT[],                   -- NULL = all
  cache_enabled         BOOLEAN NOT NULL DEFAULT TRUE,   -- v2
  created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  key_prefix  TEXT NOT NULL,                      -- e.g. "tg_live_ab12cd"
  key_hash    TEXT NOT NULL UNIQUE,               -- HMAC-SHA256(pepper, raw_key)
  name        TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at TIMESTAMPTZ,
  revoked_at  TIMESTAMPTZ
);

CREATE TABLE usage_events (
  id                 BIGSERIAL PRIMARY KEY,
  request_id         UUID NOT NULL UNIQUE,        -- idempotent inserts
  tenant_id          UUID NOT NULL,
  api_key_id         UUID NOT NULL,
  provider           TEXT,
  model              TEXT NOT NULL,
  prompt_tokens      INT  NOT NULL DEFAULT 0,
  completion_tokens  INT  NOT NULL DEFAULT 0,
  usage_estimated    BOOLEAN NOT NULL DEFAULT FALSE,     -- TRUE: provider reported no usage; tokens are tiktoken estimates
  cost_usd           NUMERIC(12,6) NOT NULL DEFAULT 0,
  saved_cost_usd     NUMERIC(12,6) NOT NULL DEFAULT 0,   -- v2: cache hits
  cache_status       TEXT NOT NULL DEFAULT 'MISS',       -- HIT | MISS | BYPASS
  status             TEXT NOT NULL,              -- success | provider_error | client_disconnect | gateway_shutdown | gateway_error | rate_limited | budget_exceeded
  attempts           INT  NOT NULL DEFAULT 1,
  latency_ms         INT,
  ttft_ms            INT,                        -- time to first token
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ON usage_events (tenant_id, created_at);

-- v2
CREATE TABLE cache_entries (
  id              BIGSERIAL PRIMARY KEY,
  tenant_id       UUID NOT NULL,
  scope_hash      TEXT NOT NULL,     -- hash(model, system prompt, prior turns, params)
  query_text      TEXT NOT NULL,     -- last user message
  embedding       VECTOR(384) NOT NULL,
  response_json   JSONB NOT NULL,
  completion_tokens INT NOT NULL,
  hit_count       INT NOT NULL DEFAULT 0,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at      TIMESTAMPTZ NOT NULL
);
-- No index on the embedding: a lookup searches one tenant's scope exactly (Phase 2.4)
CREATE INDEX ON cache_entries (tenant_id, scope_hash);
```

### 5.2 Redis keys

| Key | Type | Purpose | TTL |
|---|---|---|---|
| `tg:key:{key_hash}` | hash | cached TenantContext, plus the tenant generation it was built under | 60s; counts only while that generation is current; deleted on revoke |
| `tg:key_tenant:{key_hash}` | string | the key's tenant id, which never changes, so a lookup knows which generation to read | 24h |
| `tg:tenant_gen:{tenant_id}` | string (int) | bumped after every committed revoke or limit change | none |
| `tg:rl:rpm:{tenant_id}` | hash `{tokens, ts}` | token bucket | 2× refill window |
| `tg:rl:tpm:{tenant_id}` | hash `{tokens, ts}` | token budget bucket | 2× window |
| `tg:rl:sw:{tenant_id}` | zset | sliding window log (v2 comparison) | window |
| `tg:spend:{tenant_id}:{yyyymm}` | string (int) | month-to-date spend in micro-dollars; month in UTC by Redis time; refilled from the ledger when missing | 40 days |
| `tg:cb:{provider}` | hash `{state, window_start, requests, failures, prev_requests, prev_failures, open_until, probe, probe_until}` | circuit breaker (v2): the current and previous windows' counts estimate a sliding window; times in ms, Redis time | none |
| `tg:exact:{tenant_id}:{hash}` | string | exact-match cache (v2): the cached completion's JSON | `EXACT_CACHE_TTL_S` (24 h) |
| `tg:usage` | stream | usage events (v2) | trimmed by MAXLEN |

**Key cache invalidation uses generations, not deletes.** Deleting a tenant's entries on a change would race: a lookup that read Postgres just before a revoke could write its stale entry back just after the delete, and the revoked key would keep working until the entry expired. Instead, a change bumps `tg:tenant_gen`, which makes every entry built before it stop counting at once, on every replica. A lookup reads the generation before it queries Postgres and refills the cache only if the generation hasn't moved since. A key's first two requests read Postgres: the first only learns its tenant.

**Use server time inside Lua (`redis.call('TIME')`),** never the app's clock. Clock skew between replicas will otherwise break the limiter.

### 5.3 `config/providers.yaml`

```yaml
providers:
  - name: openai
    type: openai_compat
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY
    timeout_s: 60
    connect_timeout_s: 1.1
  - name: openrouter
    type: openai_compat
    base_url: https://openrouter.ai/api/v1
    api_key_env: OPENROUTER_API_KEY
  - name: ollama
    type: openai_compat
    base_url: http://ollama:11434/v1
    first_byte_timeout_s: 20     # v2: give up waiting for the first byte sooner (default: timeout_s)
    breaker: {cooldown_s: 60}    # v2: per-provider overrides of the defaults below

breaker:                         # v2 circuit breaker defaults (Phase 2.1)
  window_s: 10
  min_requests: 20
  failure_ratio: 0.5
  cooldown_s: 30

models:
  gpt-4o-mini:
    routes: [openai, openrouter]          # priority order (failover in v2)
    price_per_1m: {input: 0.15, output: 0.60}
  llama3.1:8b:
    routes: [ollama]
    price_per_1m: {input: 0, output: 0}
```

Prices are config values. Verify them against provider pricing pages before reporting cost numbers.

---

## 6. API

### Public (tenant API key)

| Method | Path | Notes |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI-compatible; `stream`, `stream_options.include_usage`, `temperature`, `max_tokens` |
| GET | `/v1/models` | Models allowed for this tenant |

### Admin (`Authorization: Bearer $ADMIN_TOKEN`)

| Method | Path | Notes |
|---|---|---|
| POST | `/admin/tenants` | Create with limits and budget |
| PATCH | `/admin/tenants/{id}` | Update limits (invalidates key cache) |
| POST | `/admin/tenants/{id}/keys` | Returns the raw key **once** |
| DELETE | `/admin/keys/{id}` | Revoke; must take effect within 1s |
| GET | `/admin/tenants/{id}/usage?from=&to=&group_by=day\|model` | Tokens, cost, saved cost, cache hit rate |
| GET | `/admin/providers` | Breaker states (v2) |

### Ops

`GET /healthz` (process alive), `GET /readyz` (Postgres + Redis reachable), `GET /metrics` (Prometheus).

---

## 7. Milestones

### v1 — Core gateway

**Phase 1.1: Skeleton and passthrough**
- App factory, settings, pooled `httpx.AsyncClient` created in lifespan
- Docker Compose: gateway, postgres, redis, mock_provider
- Non-streaming passthrough to one provider
- ✅ Accept: the official `openai` Python SDK with only `base_url` changed gets a valid response

**Phase 1.2: Mock provider** (build this early; everything else is tested against it)
- OpenAI-compatible `/v1/chat/completions` and `/v1/models`
- Configurable via env and per-request headers: `X-Mock-Latency-Ms`, `X-Mock-TTFT-Ms`, `X-Mock-Tokens-Per-Sec`, `X-Mock-Fail-Rate`, `X-Mock-Fail-Mode` (`500|429|timeout|drop_mid_stream`), `X-Mock-Output-Tokens`
- Returns accurate `usage` objects, including in the final stream chunk
- ✅ Accept: deterministic output when given a seed

**Phase 1.3: Streaming**
- True passthrough: forward each SSE chunk as it arrives (no buffering)
- Inject `stream_options.include_usage = true` upstream; capture usage from the final chunk
- Detect client disconnect, cancel the upstream request, and record `client_disconnect` with partial usage
- ✅ Accept: TTFT via gateway is within the overhead budget of TTFT direct to mock; a disconnect test shows the upstream request is cancelled

**Phase 1.4: Tenants and keys**
- Key format `tg_live_` + 32 bytes base62; store `HMAC-SHA256(pepper, key)`; compare in constant time
- Redis key cache with 60s TTL, explicitly invalidated on revoke or limit change (tenant generations, §5.2)
- Admin endpoints and `scripts/create_tenant.py`
- ✅ Accept: revoked key is rejected within 1s; Postgres is not queried on cache-hit auth (assert via query counter)

**Phase 1.5: Rate limiting**
- `token_bucket.lua` for RPM. `tpm_reserve.lua` reserves `estimated_prompt_tokens + max_tokens` (with a default cap if `max_tokens` is absent). RPM and TPM checks in **one** Lua call, so a request never consumes one limit while failing the other.
- `tpm_reconcile.lua` refunds or charges the difference once actual usage is known
- 429 with `Retry-After` computed from bucket state
- ✅ Accept: see concurrency tests C1–C3 below

**Phase 1.6: Usage ledger and budgets**
- Usage events go to an in-process queue; a background task batch-inserts every 500ms or 200 events
- `INSERT ... ON CONFLICT (request_id) DO NOTHING`
- Month-to-date spend kept in Redis and checked before the call; requests are rejected with 402-style error once over budget
- Graceful shutdown flushes the queue
- ✅ Accept: after a load test, `SUM(usage_events)` matches the mock provider's own served-token counter exactly, except for disconnected streams, which stay within C4's bound

**Phase 1.7: Observability and multi-replica**
- Prometheus metrics: `tollgate_requests_total{status,model,provider,cache}`, `tollgate_request_duration_seconds` histogram, `tollgate_gateway_overhead_seconds` histogram, `tollgate_ttft_seconds`, `tollgate_ratelimit_rejections_total`, `tollgate_ledger_queue_depth`
- JSON logs with `request_id`; prompts are **not** logged by default
- `docker-compose.scale.yml`: 3 replicas behind nginx
- ✅ Accept: C2 passes against 3 replicas

**v1 benchmarks:** B1 and B2 (section 9).

---

### v2 — Resilience and caching

**Phase 2.1: Failover and circuit breakers**
- Router tries providers in configured priority order, each at most once per request
- Per-provider breaker in Redis (shared across replicas): CLOSED → OPEN once at least `failure_ratio` (default 50%) of at least `min_requests` (default 20) attempts over the last `window_s` (default 10 s; a sliding window, estimated from the current and previous fixed windows) have failed → HALF_OPEN after `cooldown_s` (default 30 s) → one probe request → CLOSED or back to OPEN. Defaults in the providers file's `breaker` section, overridable per provider (§5.3)
- A breaker counts as failures: connect errors, timeouts before the first byte, 5xx, upstream 429, upstream 401/403 (the provider rejecting Tollgate's own key), and streams that drop or time out midway. Other upstream 4xx are the client's errors: the provider is up, and they count as successes. A client disconnect counts as neither.
- Retry on the next provider **only if no bytes have been sent to the client**
- Retry on: connect error, timeout before first byte, 5xx, upstream 429, upstream 401/403. Never retry other 4xx (client errors), and never retry a failure after the provider's first byte, even before the client has any: the provider may bill a completion it has started.
- If every route's breaker is OPEN: 503 (`no_provider_available`) with `Retry-After`, no provider called
- **No request ever waits on a name lookup** (`providers/resolver.py`). Each provider hostname has a background thread that looks it up every `PROVIDER_DNS_REFRESH_S` (default 5 s), one lookup at a time, so a name that hangs holds up nothing but itself; new connections only read the cached addresses. When the resolver says a name doesn't exist, nothing is kept: connecting fails at once, the attempt counts against the provider's breaker as a connect error, and the request fails over with no time lost. A lookup that gets no answer (the resolver is down or timed out) keeps the cached addresses, so a resolver's outage can't take down providers that are still up; with none cached, connecting fails at once. A connection already open needs no lookup and goes on working. TLS still verifies the provider's hostname. With an HTTP proxy configured, the proxy resolves the names and none of this applies.
- The connect timeout defaults to 1.1 s: what a provider that can't be connected to costs a request before it fails over, and just past TCP's 1 s retransmission of a lost SYN, so one lost packet doesn't count as a dead provider.
- `attempts` recorded in the usage event (§4)
- ✅ Accept: see chaos tests X1–X3; a provider whose name stops resolving doesn't slow requests to the healthy one (`tests/integration/test_provider_dns.py`)

**Phase 2.2: Durable usage pipeline**
- Replace the in-process queue with a Redis Stream (`XADD`) and a consumer group worker (`XREADGROUP` → batch insert → `XACK`)
- Pending entries are reclaimed (`XAUTOCLAIM`) if a worker dies
- **Status: not started.** Usage events currently use an in-process queue with batched inserts (Phase 1.6): up to ~0.5 s of events per replica can be lost on a hard crash; see [ARCHITECTURE.md](ARCHITECTURE.md#known-limitations-and-next-steps), known limitations.
- Accept: kill the consumer mid-load-test, restart it, and the ledger still matches mock counters exactly (zero lost, zero duplicated)

**Phase 2.3: Exact-match cache**
- Cache key = hash of (tenant, model, full messages, temperature, max_tokens, tools), and of every other request parameter that can change the answer: the SHA-256 of the canonical request body without `stream`, `stream_options` and `user`, under the tenant's own Redis key (`tg:exact:{tenant_id}:{hash}`)
- Only requests the cacheability policy allows (`policy.py`, Phase 2.4; it governs both layers) are looked up or stored; the rest are `BYPASS`
- The lookup runs inside the admission call (§4), so a hit costs no Redis round trip of its own; storing rides the settle call the request makes anyway
- Only complete successes are stored: a response with a finish reason, or a stream that reached `[DONE]`, with the provider's usage, up to `EXACT_CACHE_MAX_ENTRY_BYTES`, for `EXACT_CACHE_TTL_S` (default 24 h). Never errors or broken streams.
- Streamed and non-streamed requests share entries: a streamed request is answered by replaying the cached completion as SSE chunks (`replay.py`), a plain one as JSON
- A hit is free beyond RPM: it is admitted (budget, then rate limits) like any request, then its TPM reservation is refunded in full and nothing is added to spend. Its usage event: `success`, `cache_status = HIT`, zero tokens and cost, `saved_cost_usd` = the cached answer's usage at current prices, no provider, `attempts = 0`
- Usage events record `MISS` for a request the cache was consulted for, `BYPASS` for any other (including requests turned away before the lookup)
- ✅ Accept: identical requests hit; changing any param misses

**Phase 2.4: Semantic cache**
- **Cacheability policy** (`policy.py`, built in Phase 2.3 and governing both layers): only when `temperature <= 0.3` (configurable; a request without one runs at the provider's default, 1, so is never cached), `n` is 1, no tools/function calls (none offered, none in the conversation), tenant has cache enabled, and the client didn't send `X-Tollgate-Cache: bypass`
- **Scope:** `scope_hash` = hash(model, system prompt, all messages except the last user message, params). Only the **last user message** is embedded. Entries only match within the same scope and tenant. This prevents "same question, different conversation" false hits. Concretely, the scope is the exact-match key (Phase 2.3) of the request with its last message taken out; a request whose last message isn't a user message with text is looked up in the exact layer only.
- Lookup: top-1 by cosine similarity within scope, a candidate if `similarity >= threshold`, then checked (below). It runs only after an exact-layer miss, in Postgres (`cache_entries`, pgvector), as an exact search of the tenant's unexpired entries in that scope (found through the `(tenant_id, scope_hash)` index), so no other tenant's entries can hide or change the answer. There is no approximate index: with 3,000 of another tenant's vectors identical to the query (the same question cached by many tenants), an HNSW index filtered by tenant missed the tenant's nearest entry in most builds tested, iterative scan or not. HNSW was the fallback if B5's lookup p99 missed its target; it did, along with the embedding's share, and the phase closed with the layer off by default instead (below).
- Thresholds are chosen from the cache evaluation (section 9, B4), not by vibes. The semantic layer is off by default: it stays off until its models and thresholds are set.
- B4's result (BENCHMARKS.md): no embedding model alone meets the false-hit target at any threshold, because questions with the same words in a different order embed almost identically. With an NLI cross-encoder checking the candidate after the embedding model finds it, the target is met. So the layer has **two stages**: `all-MiniLM-L6-v2` passes the nearest entry as a candidate at a similarity of at least `SEMANTIC_CACHE_THRESHOLD` (B4: 0.68, which keeps 95% of QQP's duplicates), and `cross-encoder/nli-deberta-v3-xsmall` (`SEMANTIC_CACHE_VERIFIER`) reads the candidate's question and the request's together; it is a hit only if each entails the other, the lesser entailment probability at least `SEMANTIC_CACHE_VERIFIER_THRESHOLD` (B4: 0.90). The layer is on only when all four are set (an embedding model alone is refused: B4 found it can't meet the target); `docker-compose.semantic.yml` sets them, with each model pinned to the revision B4 measured.
- **Each model runs in a bounded thread pool of its own** (`pool.py`), off the event loop: one thread (a replica runs on one CPU, and a model's tokenizer can't be used by two threads at once) and room for `SEMANTIC_CACHE_QUEUE_SIZE` calls waiting (default 4). Two pools, so a check, about ten times the embedding's cost, never holds up an embedding on the miss path. A request that finds a pool full skips the layer: a miss, at once.
- **Timeouts:** each model's call, the wait for its thread included, has a timeout (`SEMANTIC_CACHE_EMBED_TIMEOUT_MS`, 100; `SEMANTIC_CACHE_VERIFY_TIMEOUT_MS`, 1000: about five and three times B4's p99s, so they cut off a stall rather than the usual call). A call that times out is a miss; its thread runs to the end, its result is thrown away, and it keeps its place in the pool until then.
- **Nothing is served or stored on the strength of a check that didn't complete.** Only a check that returned a finite score at or above the threshold serves a hit. Only a lookup that completed (no candidate, or a candidate the check turned down) stores the request's answer in the semantic layer afterwards: one whose pool was full, or whose embedding, lookup or check failed or timed out, stores nothing there. The exact layer still stores the answer, under its own key, which no check decides.
- Both models are loaded at startup and answer once each (in their pools' threads) before the gateway serves: a broken model stops it starting. Both live in every gateway process: with the layer on, a replica needs the raised memory limit of `docker-compose.semantic.yml`, 2 GiB (B5: a 1,420 MiB peak, file cache included, against 512 MiB without the layer).
- Server-Timing (`SERVER_TIMING`) reports the layer's stages (`semantic-embed-wait`, `semantic-embed`, `semantic-lookup`, `semantic-verify-wait`, `semantic-verify`) and how the lookup ended (`semantic;desc=hit|miss|rejected|<stage>-full|<stage>-timeout|<stage>-error`), on cached answers too; `tollgate_cache_lookups_total{layer="semantic"}` counts the same outcomes.
- Both models are `sentence-transformers` ones, an optional install extra (`.[semantic]`), run in the gateway process off the event loop. Tests use deterministic stand-ins; only benchmarks load real models.
- The semantic layer fails open: if a model or Postgres fails, takes too long or has no room, the lookup is a miss, logged (by type, never the prompt); a request never fails because of the cache
- Stream replay: cached response re-emitted as SSE chunks so streaming clients work unchanged
- TTL per entry (default 24h); usage event records `saved_cost_usd`. A hit is free beyond RPM, as an exact-layer hit is (Phase 2.3). A miss stores its complete answer afterwards, off the response path.
- Latency budget, split by outcome: the **miss path** (embed the question, then the Postgres lookup) must stay under 25 ms at p99, since every miss pays it before its provider call. The **hit path** (the miss path, plus any check a candidate must pass) is reported separately, with no target: a hit replaces a provider call that takes seconds.
- ✅ Accept (amended once B5 had reported): the false-hit rate at the chosen threshold meets its target on the eval set, B5's result below is recorded, and the layer ships **off by default**. The original criterion, a miss-path p99 under 25 ms, wasn't met, and the phase closes without it, on this trade-off.
- **B5's result** (BENCHMARKS.md; B5's workload, one replica with 1 CPU, 20 requests/s, two runs):
  - **The gain:** 2.6 points of hit rate over exact caching, 64.2% against 61.6%, and 2.6 points of cost saved, 64.1% against 61.5%. False hits stayed within target: 1.57% and 1.05% of the near-misses.
  - **The cost, on the miss path:** a p99 of 91 and 103 ms against the 25 ms target, paid before every miss's provider call. Both halves grow under load: the exact lookup with the entries in scope (p99 75 ms by 7,000), and the embedding, which shares the replica's CPU with the checks (p99 51 to 56 ms, against B4's 18.5 ms alone).
  - **The cost, on requests the cache can't serve:** their overhead's p99 during the replay was 19 and 35 ms with the layer on, against 11 ms with it off, since the models throttle a 1-CPU replica.
  - **So a deployment turns the layer on by choice**, knowing this trade-off. HNSW, the fallback named above, hasn't been switched on: it would shorten only the lookup, and bring back its blind spot. A dedicated embedding service is future work (v3).

**Phase 2.5: Sliding window limiter (comparison)**
- Implement `sliding_window.lua` (sorted-set log), selectable per tenant
- Benchmark against token bucket: Redis memory per tenant, latency, burst behavior at window boundaries
- **Status: not started.** Rate limits use the token bucket only (Phase 1.5); there is no sliding-window limiter and no comparison table yet.
- Accept: comparison table in `BENCHMARKS.md`

**v2 benchmarks:** B3, B4, B5.

---

### v3 — Polish (optional)

- Dedicated embedding service: the semantic cache's two models run outside the gateway process, so their CPU can't throttle a replica or slow requests that never touch them, the costs that keep the layer off by default (Phase 2.4). B5's numbers are the baseline to beat, with the service's own round trip counted in the miss path.
- Complexity-based routing: a simple classifier or heuristic sends easy prompts to a cheap model. Measure cost saved vs. quality loss on a small labeled set with an LLM-as-judge, and report both numbers or skip the feature.
- Grafana dashboard provisioned in Compose
- Per-tenant monthly invoice export (CSV/PDF) from the ledger
- OpenTelemetry tracing across gateway → provider
- Small admin web UI

---

## 8. Testing strategy

**Target:** ≥ 85% line coverage on `src/tollgate/`, and all of the named tests below passing in CI.

### Unit (`tests/unit/`)
- Key generation, hashing, constant-time verification
- Token estimation vs. `tiktoken` reference
- Pricing math (including zero-price local models)
- Cacheability policy and scope hashing
- Circuit breaker state transitions (time mocked)
- SSE chunk parsing and replay

### Integration (`tests/integration/`): real Postgres + Redis via testcontainers, mock provider in-process
- OpenAI SDK compatibility: sync, async, streaming, error parsing
- Auth: missing / invalid / revoked key; key cache invalidation
- 429 responses contain correct headers
- Budget exhaustion
- Usage event content for success, provider error, and client disconnect
- Admin API CRUD

### Concurrency (`tests/concurrency/`)
- **C1** Single-instance exactness: tenant `rpm_limit=100`, fire 500 concurrent requests at one gateway process → `100 ≤ admitted ≤ 100 + floor(span × rpm/60)`, the rest get 429 (`rpm_exceeded`), where `span` is the burst's duration in Redis time. The bucket refills continuously (one request every 0.6 s at 100 rpm), so a burst admits its 100 plus whatever refills before its last check: exactly 100 whenever the burst fits in 0.6 s.
  - **C1 (atomic variant)**: same tenant and burst against an in-process gateway that holds every request just before its auth + rate-limit call until all 500 have arrived, then releases them together → exactly 100 succeed, 400 get 429. A deterministic atomicity check, independent of how fast the machine delivers the burst.
- **C2** Multi-replica exactness: same as C1, spread across 3 gateway processes behind nginx, sharing Redis → the same bound, and every replica serves part of the burst
- **C3** TPM reservation: concurrent requests whose reserved tokens sum past the TPM limit → over-limit requests rejected; after reconciliation, bucket balance equals `limit - actual_used`
- **C4** Ledger accuracy: 10,000 requests → ledger totals equal mock provider counters exactly, for every status but `client_disconnect`. For disconnected streams (and any stream abandoned mid-stream, see §4), prompt tokens match exactly. Their completion tokens never exceed the mock's, and fall short by at most the tokens in flight: 1 + the stream's tokens/s × 200 ms per abandoned stream.

### Chaos (`tests/chaos/`)
- **X1** Primary returns 500 for every request → all requests succeed via secondary; breaker opens once `min_requests` attempts have failed (the ratio is then 100%)
- **X2** Primary recovers → breaker goes HALF_OPEN → CLOSED; traffic returns to primary
- **X3** Provider drops connection mid-stream → client receives a terminating error event; no retry; usage records partial tokens
- **X4** Redis restarted during load → gateway fails closed with 503 (not open), recovers without restart
- **X5** Ledger consumer killed mid-run → zero lost / duplicated events after restart (v2; not built: needs Phase 2.2, not started)

### CI (`.github/workflows/ci.yml`)
Lint (ruff), type check (mypy), unit + integration + concurrency tests, coverage report. Chaos and load tests run locally via `bench/run_all.sh`.

---

## 9. Benchmarks and target numbers

**Rules:** run against `mock_provider`, never real APIs. Record the machine (CPU, RAM, OS), Docker resource limits, gateway worker count, and k6 parameters in every result. Raw k6 JSON goes in `bench/results/`. Report p50, p95, and p99, not just averages.

| ID | Benchmark | How | Target (goal) |
|---|---|---|---|
| **B1** | Gateway overhead | Same k6 load straight to mock vs. through gateway (cache off); overhead = difference in latency | p50 < 5 ms, p99 < 20 ms at 500 RPS |
| **B1b** | Streaming TTFT overhead | Same, measuring time to first chunk | p99 < 20 ms added |
| **B2** | Throughput ceiling | Ramp RPS until p99 overhead > 50 ms or errors > 0.1% | Report max sustained RPS (1 and 3 replicas) |
| **B3** | Failover | Kill primary during a 300 RPS run | Error rate during failover < 1%; time to steady state reported |
| **B4** | Semantic cache accuracy | See below | False-hit rate ≤ 2% at chosen threshold; report recall at that threshold |
| **B5** | Cache impact | Replay a realistic workload with cache on vs. off | Report hit rate, $ saved, p50 latency on hits; miss path (embed + lookup) p99 < 25 ms; hit path reported separately |
| **B6** | Limiter comparison | Token bucket vs. sliding window | Table of memory/tenant, p99 latency, boundary burst |

### B4: Semantic cache evaluation (the most important benchmark)

**Datasets**
1. **Quora Question Pairs (QQP):** labeled duplicate / non-duplicate question pairs. Sample 5,000 balanced pairs.
2. **Adversarial near-misses** (`adversarial_pairs.jsonl`, ~200 hand-written): pairs that are lexically similar but need different answers. Examples: "What's 2+2?" vs. "What's 2+3?", "capital of Austria" vs. "capital of Australia", "how to start a Docker container" vs. "how to stop a Docker container", negations, different numbers, different units, different years. Plus ~50 **hard positives**: the same question worded with little overlap, which should hit, so the adversarial set reports recall too.

QQP's text is not committed: `build_pairs.py` downloads it from GLUE's distribution, checks its checksum, and samples with a fixed seed; only the sampled pair IDs are committed.

**Procedure** (`eval_threshold.py`)
- Embed both sides of each pair, compute cosine similarity
- Sweep thresholds 0.80 → 0.99 in 0.01 steps
- At each threshold: false-hit rate (non-duplicates that would hit) and recall (duplicates that would hit), reported separately for QQP and adversarial sets
- Both also by category: each category of the adversarial set (and QQP as one), at the chosen threshold and across the sweep, with the near-misses that hit at the chosen threshold listed. Every rate is reported with the counts behind it ("1.57% (3/191)"): one adversarial pair moves its rate by half a point.
- Choose the lowest threshold where false-hit rate ≤ 2% on **both** sets
- Plot the curves; commit the chart

**Embedding model comparison** (`compare_embedders.py`)

| Model | Dim |
|---|---|
| BAAI/bge-small-en-v1.5 | 384 |
| sentence-transformers/all-MiniLM-L6-v2 | 384 |
| intfloat/e5-small-v2 | 384 |
| thenlper/gte-small | 384 |

Compare on recall at 2% false-hit rate, CPU embed latency (p50/p99 per query), and memory. The winner becomes the default. This is the "I picked the embedding model from my own benchmarks" story, so keep the table.

**Second stage** (`two_stage.py`, added after the first B4 run found no embedding model meets the target alone: questions with the same words in a different order embed almost identically)
- Stage 1: the embedding model passes a candidate at a loose threshold, the highest that keeps 95% of QQP duplicates; report hard-positive recall there, to show what stage 1 loses
- Stage 2: a cross-encoder reads both questions together and decides; its threshold is chosen by the same 2% rule. Two cross-encoders, neither trained on QQP (per their model cards): an NLI model, matching only if each question entails the other, and an STS-trained one
- Report each pairing's rates as above, the cross-encoders' latency and memory, and the hit path (embed, then verify) on one thread

### B5: Realistic workload

`make_workload.py` builds a 20,000-request stream:
- Base queries sampled from MS MARCO queries with a Zipf distribution (s ≈ 1.1), so popular questions repeat like real traffic
- 15% of repeats replaced with a QQP paraphrase of the original
- 5% adversarial near-misses mixed in

State this workload alongside every hit-rate and cost number. Hit rate on a different workload will differ, and the README should say so.

As built (`bench/workloads/make_workload.py`; only ids are committed, in `b5_workload.json`):
- **Base:** 20,000 MS MARCO train queries in a random order, drawn with Zipf s = 1.1.
- **Paraphrases:** an MS MARCO query has no QQP paraphrase, so these are QQP duplicate pairs of their own. The first question is asked once, and its duplicate at least 100 requests later. There are as many as make them 15% of all repeats. They come from QQP's train split, none sharing a question with B4's sample, so nothing B4 tuned on comes back.
- **Near-misses:** 5% of requests: each of B4's 191 near-miss pairs once (the first question, then its partner at least 100 requests later), the rest word-for-word repeats of a first question.

Replay (`bench/k6/cache_workload.js`, run by `bench/run_v2.sh`):
- One gateway replica (1 CPU), at 20 requests/s, from an empty cache, with the semantic layer off and then on. The mock answers each request in 1 s (128 tokens), seeded, so every answer names the question it was first given for, and a semantic hit can be checked against what it served.
- Alongside: B1's non-cacheable request, through the gateway and straight to the mock at once, 20/s each, first on its own and then during the replay. The difference is the gateway's overhead for requests the cache can't serve, with the layer on and off.
- Reported, with counts: hit rates by layer and request kind, false hits, cost saved (from the ledger), latency of hits and misses, the miss path (embed, its wait, lookup) and hit path (plus the check) from Server-Timing, the rejected-candidate rate and its cost, the layer's skips, and the gateway's CPU and memory.

B3 as built (`bench/k6/failover.js`, run by `bench/run_v2.sh`): B2's non-streamed request through nginx to 3 fresh replicas. Each run warms up for 10 s, then is measured for 120 s, with `docker kill` of the primary mock 40 s in. SPEC's 300 RPS is above both B2 ceilings (250 RPS with 1 replica, 275 with 3), so B3 also runs at 200 RPS, as B1 runs below its ceiling, and 300 RPS is an overload note. Time to steady state is from the kill to the first 10 s in which no request fails and every second's p99 is within twice the pre-kill p99.

B3's result (BENCHMARKS.md): with Phase 2.1's background name lookups, no request failed in 5 runs at 200 RPS (0/119,497) and 1 at 300 (0/35,711), and steady state came 6 to 13 s after the kill. Until the primary's breaker opens, about 6 s after the kill, each request waits out the connect timeout and then succeeds on the secondary. The first runs missed the target (37 to 96% of requests failed from the kill on at 300 RPS, 1.3 to 2.9% at 200 RPS) and found why: a killed container's name takes seconds to fail to resolve, a lookup a request gives up on stays queued on the event loop's few lookup threads, and the healthy provider's lookups waited behind them.

---

## 10. Security and correctness notes

- Never log raw API keys, provider keys, or prompts. There is no `LOG_PROMPTS` switch to turn prompt logging on: CLAUDE.md forbids logging them at all. A test drives every request path at DEBUG with canary prompts and keys and checks none reaches the logs
- Provider API keys come only from env, never from the DB or config files
- Admin endpoints require either the separate admin token (`Authorization: Bearer $ADMIN_TOKEN`) or a logged-in admin's session cookie; a session request that changes anything must also carry the session's CSRF token (`X-CSRF-Token` header or `csrf_token` form field). A developer's session gets 403
- Rate limiting and auth fail **closed** if Redis is down (503), not open
- Request body size limit (e.g. 1 MB)
- Upstream timeouts: connect 1.1 s, first byte configurable, total configurable

---

## 11. Definition of done (per milestone)

- [ ] All acceptance criteria for every phase pass
- [ ] Named tests (C*, X*) pass
- [ ] Coverage ≥ 85%
- [ ] Benchmarks for the milestone run and recorded in `BENCHMARKS.md` with hardware + workload
- [ ] README updated: architecture diagram, quickstart (`docker compose up` → working curl in under 5 minutes), headline numbers linked to `BENCHMARKS.md`

---

## 12. Resume bullet templates

Fill these in **only** with numbers from `BENCHMARKS.md`:

- Built **Tollgate**, an OpenAI-compatible LLM gateway (FastAPI, PostgreSQL, Redis) with multi-tenant API keys, SSE streaming passthrough, and per-tenant usage metering, adding p99 overhead of __ ms at __ RPS.
- Implemented atomic RPM/TPM rate limiting with Redis Lua scripts, enforcing exact limits under __ concurrent requests across 3 gateway replicas.
- Added provider failover with Redis-backed circuit breakers, keeping error rate under __% during a simulated provider outage.
- Designed a scoped semantic cache on pgvector; benchmarked 4 embedding models on __k labeled pairs plus adversarial near-misses to select a threshold with ≤ __% false-hit rate, saving __% of LLM spend at __% hit rate on a Zipf-distributed workload.
- Built a durable usage pipeline on Redis Streams with idempotent inserts, verified to lose zero events under consumer crashes across __k requests.
